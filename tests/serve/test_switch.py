"""Tests for the switch at sync (serve/connect.py): a connected Mac moves to the shared server.

Every seam is a fake: launchd through ``FakeLaunchctl``, the answer check
through ``FakeAnswer``, and Claude Code's CLI through ``FakeClaude``, which
edits the config under ``CLAUDE_CONFIG_DIR`` as the real CLI does. All three
log to one file, so a test reads every call the switch made, in order.
"""

import datetime
import fcntl
import hashlib
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import IO, NoReturn

import pytest

from dex_engine.pipeline.issues import file_reports
from dex_engine.serve import launchd
from dex_engine.serve.connect import (
    SERVER,
    Switch,
    SwitchFailure,
    SwitchResult,
    code_config_path,
    switch_code,
    switch_issue,
)
from tests.pipeline.test_issues import FakeGh

from .conftest import BOOTOUT, JOB, JOB_PORT, JOB_URL, PRINT, FakeAnswer, FakeLaunchctl, load

# Another server the owner filed: whatever the switch does, it stays.
OTHER = {"type": "stdio", "command": "/opt/other/bin/other-server", "args": [], "env": {}}

SWITCHED = Switch(SwitchResult.SWITCHED)


class FakeClaude:
    """``claude mcp`` as the real CLI edits its config, logging each call.

    It refuses as the real one was seen to — an add onto a name already
    there, a remove of a name that is not — and also refuses any call that
    starts with one of ``refuse``, writing nothing, or with one of ``landed``,
    after making its write anyway, or with one of ``torn``, leaving the
    config half written, as a session rewriting it at that moment can.
    """

    def __init__(
        self,
        log: Path,
        *,
        refuse: Sequence[str] = (),
        landed: Sequence[str] = (),
        torn: Sequence[str] = (),
    ) -> None:
        self.log = log
        self.refuse = tuple(refuse)
        self.landed = tuple(landed)
        self.torn = tuple(torn)

    def __call__(self, *args: str) -> str:
        call = " ".join(args)
        with self.log.open("a", encoding="utf-8") as out:
            out.write(f"mcp {call}\n")
        if call.startswith(self.refuse):
            raise ValueError(f"`claude mcp {call}` failed: refused")
        if call.startswith(self.torn):
            code_config_path().write_text('{"mcpServers": {"dex": {"ty', encoding="utf-8")
            raise ValueError(f"`claude mcp {call}` failed: exit 1")
        self.write(args)
        if call.startswith(self.landed):
            raise ValueError(f"`claude mcp {call}` failed: exit 1")
        return ""

    @staticmethod
    def write(args: Sequence[str]) -> None:
        """Make the call's change to the config, refusing as the real CLI does."""
        config = code_config_path()
        data = json.loads(config.read_text(encoding="utf-8")) if config.exists() else {}
        servers = data.setdefault("mcpServers", {})
        verb, rest = args[0], list(args[3:])
        if verb == "remove":
            if rest[0] not in servers:
                raise ValueError(f'No MCP server named "{rest[0]}" in user scope')
            del servers[rest[0]]
        else:
            name, entry = _added(rest)
            if name in servers:
                raise ValueError(f"MCP server {name} already exists in user config")
            servers[name] = entry
        config.write_text(json.dumps(data), encoding="utf-8")


def _added(rest: list[str]) -> tuple[str, dict]:
    """The name and entry one ``add`` files, in the shapes the real CLI writes."""
    if rest[:2] == ["--transport", "http"]:
        return rest[2], {"type": "http", "url": rest[3]}
    at = rest.index("--")
    env = dict(flag.split("=", 1) for flag in rest[1:at][1::2])
    return rest[0], {"type": "stdio", "command": rest[at + 1], "args": rest[at + 2 :], "env": env}


@pytest.fixture(autouse=True)
def _nowhere_near_the_real_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Claude Code's config, the job and the lock inside the tmp tree, and Claude Code installed.

    The ``claude`` on PATH only makes the client count as installed: every
    call the switch makes goes through ``FakeClaude``. Claude Code's config
    is a folder of its own, as the real one is, since a PATH entry under it
    is left out of the job's PATH.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    claude = tmp_path / ".claude"
    claude.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    bin_dir = tmp_path / "path-bin"
    bin_dir.mkdir()
    stub = bin_dir / "claude"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))


@pytest.fixture
def log(tmp_path: Path) -> Path:
    return tmp_path / "calls.log"


@pytest.fixture
def home(tmp_path: Path) -> Path:
    return tmp_path / "job-home"


@pytest.fixture
def anchored(roots: list[Path]) -> list[Path]:
    """The two instances, each carrying the shim a client runs, both synced to this release."""
    for root in roots:
        shim = root / "bin" / "dex"
        shim.parent.mkdir(parents=True, exist_ok=True)
        shim.write_text("#!/bin/sh\n", encoding="utf-8")
        pin(root, f"v{VERSION}")
    return roots


def pin(root: Path, tag: str) -> None:
    """Pin ``root`` to ``tag``, as its own sync would."""
    (root / ".dex-engine-pin").write_text(f"{tag} {'a' * 40}\n", encoding="utf-8")


def shim(root: Path) -> str:
    return str(root / "bin" / "dex")


def stdio(anchor: Path, *served: Path, env: dict[str, str] | None = None) -> dict:
    """The stdio entry connect files for Claude Code, as the real CLI stores it."""
    args = ["serve"]
    for root in served:
        args += ["--instance", str(root)]
    return {"type": "stdio", "command": shim(anchor), "args": args, "env": env or {}}


def file_entry(entry: object) -> None:
    """Claude Code's config holding ``entry`` as dex, beside the owner's other server."""
    servers = {"other": OTHER} if entry is None else {"other": OTHER, SERVER: entry}
    code_config_path().write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")


def servers() -> dict:
    return json.loads(code_config_path().read_text(encoding="utf-8"))["mcpServers"]


def calls(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


# The release and the moment every switch here runs as, unless a test says otherwise.
VERSION = "0.9.0"
NOW = datetime.datetime(2026, 12, 17, 17, 0, tzinfo=datetime.UTC)


def switch(  # noqa: PLR0913 — one keyword per seam a test swaps
    root: Path,
    log: Path,
    home: Path,
    *,
    platform: str = "darwin",
    claude: FakeClaude | None = None,
    launchctl: launchd.Launchctl | None = None,
    answer: FakeAnswer | None = None,
    lock: Path | None = None,
    version: str = VERSION,
    now: datetime.datetime = NOW,
    sleep: Callable[[float], None] | None = None,
) -> Switch | None:
    """The switch for ``root``, against a throwaway job under ``home``, through fakes."""
    return switch_code(
        root,
        engine_version=version,
        now=lambda: now,
        platform=platform,
        claude=claude or FakeClaude(log),
        launchctl=launchctl or FakeLaunchctl(log),
        answer=answer or FakeAnswer(log),
        sleep=sleep or [].append,
        home=home,
        label=JOB,
        port=JOB_PORT,
        lock=lock or home.parent / "switch.lock",
    )


def failure_record(home: Path) -> Path:
    """Where a failed move is remembered: beside the lock :func:`switch` takes."""
    return home.parent / "switch.failed"


HTTP_ADD = f"mcp add -s user --transport http {SERVER} {JOB_URL}"
REMOVE = f"mcp remove -s user {SERVER}"


class TestWhenItActs:
    """Each condition failing on its own: no call at all, no outcome, nothing changed."""

    def unchanged(self, outcome: Switch | None, log: Path, home: Path, before: dict) -> None:
        assert outcome is None
        assert calls(log) == []
        assert servers() == before
        assert not launchd.plist_path(JOB, home).exists()

    def test_off_macos(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        before = servers()
        outcome = switch(anchored[0], log, home, platform="linux")
        self.unchanged(outcome, log, home, before)

    def test_without_claude_code(self, anchored, log, home, monkeypatch):
        file_entry(stdio(anchored[0], *anchored))
        before = servers()
        monkeypatch.setenv("PATH", str(home.parent / "nowhere"))
        self.unchanged(switch(anchored[0], log, home), log, home, before)

    def test_with_no_config_at_all(self, anchored, log, home):
        assert switch(anchored[0], log, home) is None
        assert calls(log) == []
        assert not code_config_path().exists()

    def test_with_no_dex_entry(self, anchored, log, home):
        file_entry(None)
        self.unchanged(switch(anchored[0], log, home), log, home, {"other": OTHER})

    def test_with_someone_else_s_launcher(self, anchored, log, home):
        file_entry({**stdio(anchored[0], *anchored), "command": "/opt/other/bin/other-server"})
        before = servers()
        self.unchanged(switch(anchored[0], log, home), log, home, before)

    def test_with_a_bin_dex_outside_any_instance(self, anchored, log, home, tmp_path):
        elsewhere = tmp_path / "elsewhere"
        (elsewhere / "bin").mkdir(parents=True)
        (elsewhere / "bin" / "dex").write_text("#!/bin/sh\n", encoding="utf-8")
        file_entry(stdio(elsewhere, *anchored))
        before = servers()
        self.unchanged(switch(anchored[0], log, home), log, home, before)

    def test_with_another_program_in_an_instance_s_bin(self, anchored, log, home):
        other = anchored[0] / "bin" / "dex-old"
        other.write_text("#!/bin/sh\n", encoding="utf-8")
        file_entry({**stdio(anchored[0], *anchored), "command": str(other)})
        before = servers()
        self.unchanged(switch(anchored[0], log, home), log, home, before)

    def test_with_the_launcher_filed_as_another_transport(self, anchored, log, home):
        file_entry({**stdio(anchored[0], *anchored), "type": "sse"})
        before = servers()
        self.unchanged(switch(anchored[0], log, home), log, home, before)

    @pytest.mark.parametrize(
        "reshape",
        [
            pytest.param(
                lambda entry: {**entry, "command": [entry["command"]]},
                id="a command that is not a string",
            ),
            pytest.param(
                lambda entry: {**entry, "args": [*entry["args"], 1]},
                id="arguments that are not all strings",
            ),
            pytest.param(
                lambda entry: {**entry, "env": ["PATH=/usr/bin"]},
                id="an environment that is not a mapping",
            ),
            pytest.param(
                lambda entry: {**entry, "env": {"PATH": 1}},
                id="an environment value that is not a string",
            ),
        ],
    )
    def test_with_a_launcher_of_another_shape(self, anchored, log, home, reshape):
        file_entry(reshape(stdio(anchored[0], *anchored)))
        before = servers()
        self.unchanged(switch(anchored[0], log, home), log, home, before)

    def test_with_a_relative_launcher(self, anchored, log, home):
        file_entry({**stdio(anchored[0], *anchored), "command": "bin/dex"})
        before = servers()
        self.unchanged(switch(anchored[0], log, home), log, home, before)

    def test_when_the_entry_does_not_serve_the_instance_syncing(self, anchored, log, home):
        file_entry(stdio(anchored[0], anchored[0]))
        before = servers()
        self.unchanged(switch(anchored[1], log, home), log, home, before)

    def test_with_an_http_entry_at_another_url(self, anchored, log, home):
        file_entry({"type": "http", "url": "http://127.0.0.1:9999/mcp"})
        before = servers()
        self.unchanged(switch(anchored[0], log, home), log, home, before)

    def test_when_the_anchor_s_shim_is_gone(self, anchored, log, home):
        # The stdio entry cannot launch either: a server installed from it
        # would never answer, and switching cannot mend it.
        file_entry(stdio(anchored[0], *anchored))
        (anchored[0] / "bin" / "dex").unlink()
        before = servers()
        self.unchanged(switch(anchored[0], log, home), log, home, before)

    def test_when_a_served_root_is_no_longer_an_instance(self, anchored, log, home, tmp_path):
        # The server refuses such a roster at startup, as the stdio one does.
        gone = tmp_path / "dex-gone"
        file_entry(stdio(anchored[0], anchored[0], gone))
        before = servers()
        self.unchanged(switch(anchored[0], log, home), log, home, before)


class TestTheSwitch:
    def test_the_server_answers_before_the_entry_is_rewritten(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        assert switch(anchored[0], log, home) == SWITCHED
        assert calls(log) == [*load(home), f"answer {JOB_URL}", REMOVE, HTTP_ADD]

    def test_claude_code_now_holds_the_shared_server_s_url(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        switch(anchored[1], log, home)
        assert servers() == {"other": OTHER, SERVER: {"type": "http", "url": JOB_URL}}

    def test_the_job_is_the_entry_s_anchor_and_roots_in_their_order(self, anchored, log, home):
        file_entry(stdio(anchored[0], anchored[1], anchored[0]))
        switch(anchored[0], log, home)
        assert launchd.read_job(label=JOB, home=home) == launchd.Served(
            anchored[0], (anchored[1], anchored[0])
        )

    def test_the_job_carries_the_running_path(self, anchored, log, home, monkeypatch):
        monkeypatch.setenv("PATH", f"{home.parent / 'path-bin'}:/opt/homebrew/bin")
        file_entry(stdio(anchored[0], *anchored))
        switch(anchored[0], log, home)
        assert launchd.plist_path(JOB, home).read_bytes() == launchd.render(
            anchored[0],
            anchored,
            path=f"{home.parent / 'path-bin'}:/opt/homebrew/bin",
            label=JOB,
            port=JOB_PORT,
            home=home,
        )

    def test_an_entry_with_no_type_is_read_as_stdio(self, anchored, log, home):
        entry = stdio(anchored[0], *anchored)
        del entry["type"]
        file_entry(entry)
        assert switch(anchored[0], log, home) == SWITCHED

    def test_an_entry_with_no_environment_is_moved(self, anchored, log, home):
        entry = stdio(anchored[0], *anchored)
        del entry["type"], entry["env"]
        file_entry(entry)
        assert switch(anchored[0], log, home) == SWITCHED

    def test_the_answer_check_is_told_the_job_s_home(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        answer = FakeAnswer(log)
        switch(anchored[0], log, home, answer=answer)
        assert answer.home == home

    def test_a_server_still_running_under_the_label_is_waited_out(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        slept: list[float] = []
        launchctl = FakeLaunchctl(log, loaded=True, lingers=2)
        outcome = switch(anchored[0], log, home, launchctl=launchctl, sleep=slept.append)
        assert outcome == SWITCHED
        assert slept == [0.1, 0.1]

    def test_the_lock_and_the_failure_record_live_in_the_user_s_caches(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        caches = home / "Library" / "Caches" / "dex"
        switch_code(
            anchored[0],
            engine_version=VERSION,
            now=lambda: NOW,
            platform="darwin",
            claude=FakeClaude(log),
            launchctl=FakeLaunchctl(log),
            answer=FakeAnswer(log, error="no answer"),
            home=home,
            label=JOB,
            port=JOB_PORT,
        )
        assert (caches / "shared-server-switch.lock").is_file()
        assert (caches / "shared-server-switch.failed").is_file()


class TestAFailedSwitch:
    """The job is taken away again, and Claude Code keeps a dex entry that works."""

    def test_a_job_launchd_refuses(self, anchored, log, home):
        before = stdio(anchored[0], *anchored)
        file_entry(before)
        launchctl = FakeLaunchctl(log, refusals=1)
        outcome = switch(anchored[0], log, home, launchctl=launchctl)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.JOB_LOAD_FAILED)
        assert calls(log) == [*load(home), BOOTOUT, PRINT]
        assert not launchd.plist_path(JOB, home).exists()
        assert servers()[SERVER] == before

    def test_a_plist_that_cannot_be_written(self, anchored, log, home):
        # A file where the LaunchAgents folder should be.
        (home / "Library").mkdir(parents=True)
        (home / "Library" / "LaunchAgents").write_text("", encoding="utf-8")
        before = stdio(anchored[0], *anchored)
        file_entry(before)
        outcome = switch(anchored[0], log, home)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.JOB_LOAD_FAILED)
        assert servers()[SERVER] == before

    def test_a_server_that_never_answers(self, anchored, log, home):
        before = stdio(anchored[0], *anchored)
        file_entry(before)
        launchctl = FakeLaunchctl(log)
        answer = FakeAnswer(log, error="no answer within 60 seconds")
        outcome = switch(anchored[0], log, home, launchctl=launchctl, answer=answer)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.NO_ANSWER)
        assert calls(log) == [*load(home), f"answer {JOB_URL}", BOOTOUT, PRINT]
        assert not launchctl.loaded
        assert not launchd.plist_path(JOB, home).exists()
        assert servers()[SERVER] == before

    def test_a_job_still_running_when_taken_away_is_waited_out(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        launchctl = FakeLaunchctl(log, lingers=2)
        slept: list[float] = []
        outcome = switch(
            anchored[0],
            log,
            home,
            launchctl=launchctl,
            answer=FakeAnswer(log, error="no answer"),
            sleep=slept.append,
        )
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.NO_ANSWER)
        assert slept == [0.1, 0.1]
        assert not launchctl.loaded

    def test_a_job_launchctl_cannot_be_run_to_take_away_still_says_why(self, anchored, log, home):
        before = stdio(anchored[0], *anchored)
        file_entry(before)
        launchctl = FakeLaunchctl(log)

        def gone(args: Sequence[str]):
            if launchctl.loaded:
                raise FileNotFoundError(2, "No such file or directory", "/bin/launchctl")
            return launchctl(args)

        answer = FakeAnswer(log, error="no answer")
        outcome = switch(anchored[0], log, home, launchctl=gone, answer=answer)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.NO_ANSWER)
        assert servers()[SERVER] == before

    def test_a_job_that_cannot_be_seen_to_go_keeps_its_plist(self, anchored, log, home):
        before = stdio(anchored[0], *anchored)
        file_entry(before)
        launchctl = FakeLaunchctl(log)

        class Unanswered(FakeAnswer):
            def __call__(self, address: str, *, home: Path | None) -> None:
                launchctl.unanswered = ("print",)
                super().__call__(address, home=home)

        answer = Unanswered(log, error="no answer")
        outcome = switch(anchored[0], log, home, launchctl=launchctl, answer=answer)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.NO_ANSWER)
        assert calls(log)[-2:] == [BOOTOUT, PRINT]
        assert launchd.plist_path(JOB, home).exists()
        assert servers()[SERVER] == before

    def test_a_remove_the_cli_refuses(self, anchored, log, home):
        before = stdio(anchored[0], *anchored)
        file_entry(before)
        launchctl = FakeLaunchctl(log)
        claude = FakeClaude(log, refuse=["remove"])
        outcome = switch(anchored[0], log, home, claude=claude, launchctl=launchctl)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.ENTRY_REWRITE_FAILED)
        assert calls(log)[-3:] == [REMOVE, BOOTOUT, PRINT]
        assert not launchctl.loaded
        assert servers()[SERVER] == before

    def test_an_add_that_fails_after_the_remove_puts_the_stdio_entry_back(
        self, anchored, log, home
    ):
        before = stdio(anchored[0], *anchored)
        file_entry(before)
        launchctl = FakeLaunchctl(log)
        claude = FakeClaude(log, refuse=["add -s user --transport http"])
        outcome = switch(anchored[0], log, home, claude=claude, launchctl=launchctl)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.ENTRY_REWRITE_FAILED)
        assert calls(log)[-5:] == [
            REMOVE,
            HTTP_ADD,
            (
                f"mcp add -s user {SERVER} -- {shim(anchored[0])} serve "
                f"--instance {anchored[0]} --instance {anchored[1]}"
            ),
            BOOTOUT,
            PRINT,
        ]
        assert servers() == {"other": OTHER, SERVER: before}
        assert not launchctl.loaded
        assert not launchd.plist_path(JOB, home).exists()

    def test_the_put_back_keeps_the_entry_s_environment(self, anchored, log, home):
        before = stdio(anchored[0], *anchored, env={"A": "1", "B": "two=2"})
        file_entry(before)
        claude = FakeClaude(log, refuse=["add -s user --transport http"])
        switch(anchored[0], log, home, claude=claude)
        # The flags after the name, where the real CLI was seen to take them
        # on 2026-12-17: before it, its variadic -e would swallow the name.
        assert (
            f"mcp add -s user {SERVER} -e A=1 -e B=two=2 -- {shim(anchored[0])} serve "
            f"--instance {anchored[0]} --instance {anchored[1]}"
        ) in calls(log)
        assert servers()[SERVER] == before


class TestARefusedRewrite:
    """What a refused rewrite left is read back and acted on, whatever the CLI said."""

    def test_an_add_that_landed_but_was_refused_is_a_switch(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        # An earlier failure on another release, which a switch clears.
        failure_record(home).write_text(json.dumps({"engine": "0.8.0", "at": NOW.isoformat()}))
        launchctl = FakeLaunchctl(log)
        claude = FakeClaude(log, landed=["add -s user --transport http"])
        outcome = switch(anchored[0], log, home, claude=claude, launchctl=launchctl)
        assert outcome == SWITCHED
        assert calls(log)[-2:] == [REMOVE, HTTP_ADD]
        assert servers()[SERVER] == {"type": "http", "url": JOB_URL}
        assert launchctl.loaded
        assert launchd.plist_path(JOB, home).exists()
        assert not failure_record(home).exists()

    def test_a_remove_that_landed_but_was_refused_puts_the_entry_back(self, anchored, log, home):
        before = stdio(anchored[0], *anchored)
        file_entry(before)
        launchctl = FakeLaunchctl(log)
        claude = FakeClaude(log, landed=["remove"])
        outcome = switch(anchored[0], log, home, claude=claude, launchctl=launchctl)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.ENTRY_REWRITE_FAILED)
        assert servers()[SERVER] == before
        assert not launchctl.loaded
        assert not launchd.plist_path(JOB, home).exists()

    def test_a_put_back_refused_too_keeps_the_job_and_says_the_entry_is_lost(
        self, anchored, log, home
    ):
        file_entry(stdio(anchored[0], *anchored))
        launchctl = FakeLaunchctl(log)
        claude = FakeClaude(log, refuse=["add -s user"])
        outcome = switch(anchored[0], log, home, claude=claude, launchctl=launchctl)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.ENTRY_LOST)
        assert calls(log)[-3:] == [
            REMOVE,
            HTTP_ADD,
            (
                f"mcp add -s user {SERVER} -- {shim(anchored[0])} serve "
                f"--instance {anchored[0]} --instance {anchored[1]}"
            ),
        ]
        assert SERVER not in servers()
        assert launchctl.loaded
        assert launchd.plist_path(JOB, home).exists()


class TestATornConfig:
    """Claude Code's config caught mid-write is read again, never taken for a lost entry."""

    def test_one_that_never_reads_keeps_the_job_for_the_next_move(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        launchctl = FakeLaunchctl(log)
        claude = FakeClaude(log, torn=["add -s user --transport http"])
        slept: list[float] = []
        outcome = switch(
            anchored[0], log, home, claude=claude, launchctl=launchctl, sleep=slept.append
        )
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.ENTRY_REWRITE_FAILED)
        assert slept == [0.1, 0.1, 0.1, 0.1]
        assert calls(log)[-2:] == [REMOVE, HTTP_ADD]
        assert launchctl.loaded
        assert launchd.plist_path(JOB, home).exists()

    def test_one_that_reads_on_a_later_look_is_acted_on(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        claude = FakeClaude(log, torn=["add -s user --transport http"])
        slept: list[float] = []

        def written_meanwhile(seconds: float) -> None:
            slept.append(seconds)
            if len(slept) == 2:
                file_entry({"type": "http", "url": JOB_URL})

        outcome = switch(anchored[0], log, home, claude=claude, sleep=written_meanwhile)
        assert outcome == SWITCHED
        assert slept == [0.1, 0.1]

    def test_a_put_back_caught_mid_write_is_read_again(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        launchctl = FakeLaunchctl(log)
        claude = FakeClaude(log, refuse=["add -s user --transport"], torn=[f"add -s user {SERVER}"])
        slept: list[float] = []
        outcome = switch(
            anchored[0], log, home, claude=claude, launchctl=launchctl, sleep=slept.append
        )
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.ENTRY_REWRITE_FAILED)
        assert slept == [0.1, 0.1, 0.1, 0.1]
        assert launchctl.loaded


class TestTheAnchor:
    """The job runs the anchor's shim, so the move waits until the anchor runs this release."""

    def test_an_instance_syncing_ahead_of_its_anchor_does_nothing(self, anchored, log, home):
        before = stdio(anchored[0], *anchored)
        file_entry(before)
        pin(anchored[0], "v0.8.0")
        assert switch(anchored[1], log, home) is None
        assert calls(log) == []
        assert servers()[SERVER] == before
        assert not failure_record(home).exists()
        assert not launchd.plist_path(JOB, home).exists()

    def test_the_anchor_s_own_sync_then_moves_it(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        pin(anchored[0], "v0.8.0")
        switch(anchored[1], log, home)
        pin(anchored[0], f"v{VERSION}")
        assert switch(anchored[0], log, home) == SWITCHED

    def test_an_instance_syncing_after_its_anchor_moves_it(self, anchored, log, home):
        # Its own pin is no matter: it is not what the job runs.
        file_entry(stdio(anchored[0], *anchored))
        pin(anchored[1], "v0.8.0")
        assert switch(anchored[1], log, home) == SWITCHED

    def test_a_tag_without_its_v_names_the_release(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        pin(anchored[0], VERSION)
        assert switch(anchored[1], log, home) == SWITCHED

    def test_an_anchor_with_no_pin_does_nothing(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        (anchored[0] / ".dex-engine-pin").unlink()
        assert switch(anchored[1], log, home) is None
        assert calls(log) == []

    def test_an_anchor_whose_pin_will_not_read_does_nothing(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        (anchored[0] / ".dex-engine-pin").write_bytes(b"v0.9.0 \xff\xfe\n")
        assert switch(anchored[1], log, home) is None
        assert calls(log) == []


class TestTheLock:
    def test_another_sync_holding_it_means_nothing_this_time(self, anchored, log, home, tmp_path):
        before = stdio(anchored[0], *anchored)
        file_entry(before)
        lock = tmp_path / "held.lock"
        with lock.open("a", encoding="utf-8") as held:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
            outcome = switch(anchored[0], log, home, lock=lock)
        assert outcome is None
        assert calls(log) == []
        assert servers()[SERVER] == before

    def test_an_entry_another_sync_just_switched_is_left_alone(
        self, anchored, log, home, monkeypatch
    ):
        # The other sync finishes in the moment before this one takes the
        # lock, so the entry read first is not the entry there now.
        file_entry(stdio(anchored[0], *anchored))
        real = fcntl.flock

        def switched_meanwhile(fd: IO[str], operation: int) -> None:
            file_entry({"type": "http", "url": JOB_URL})
            real(fd, operation)

        monkeypatch.setattr(fcntl, "flock", switched_meanwhile)
        assert switch(anchored[0], log, home) is None
        assert calls(log) == []
        assert servers()[SERVER] == {"type": "http", "url": JOB_URL}


@pytest.fixture
def switched(anchored: list[Path], home: Path) -> list[Path]:
    """A machine already switched: the shared server's entry, and its job's plist on disk."""
    file_entry({"type": "http", "url": JOB_URL})
    plist = launchd.plist_path(JOB, home)
    plist.parent.mkdir(parents=True)
    plist.write_bytes(
        launchd.render(anchored[0], anchored, path="/usr/bin", label=JOB, port=JOB_PORT, home=home)
    )
    return anchored


class TestOnceSwitched:
    """Every later sync keeps the job loaded, and never takes a job away."""

    def test_a_loaded_job_is_left_alone(self, switched, log, home):
        launchctl = FakeLaunchctl(log, loaded=True)
        assert switch(switched[0], log, home, launchctl=launchctl) is None
        assert calls(log) == [PRINT]
        assert launchctl.loaded

    def test_a_job_that_is_not_loaded_is_loaded_again(self, switched, log, home):
        launchctl = FakeLaunchctl(log)
        outcome = switch(switched[0], log, home, launchctl=launchctl)
        assert outcome == Switch(SwitchResult.RELOADED)
        assert calls(log) == [PRINT, *load(home)]
        assert launchctl.loaded

    def test_a_job_launchctl_will_not_report_on_is_left_alone(self, switched, log, home):
        # It may be serving sessions now; a reload would drop them.
        launchctl = FakeLaunchctl(log, loaded=True, unanswered=["print"])
        assert switch(switched[0], log, home, launchctl=launchctl) is None
        assert calls(log) == [PRINT]
        assert launchctl.loaded

    def test_a_reload_launchd_refuses_leaves_the_job_in_place(self, switched, log, home):
        plist = launchd.plist_path(JOB, home).read_bytes()
        outcome = switch(switched[0], log, home, launchctl=FakeLaunchctl(log, refusals=1))
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.RELOAD_FAILED)
        assert launchd.plist_path(JOB, home).read_bytes() == plist
        assert servers()[SERVER] == {"type": "http", "url": JOB_URL}

    def test_a_job_whose_plist_is_gone(self, switched, log, home):
        launchd.plist_path(JOB, home).unlink()
        outcome = switch(switched[0], log, home)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.JOB_MISSING)
        assert calls(log) == []
        assert servers()[SERVER] == {"type": "http", "url": JOB_URL}

    def test_a_job_whose_plist_cannot_be_read(self, switched, log, home):
        launchd.plist_path(JOB, home).write_text("not a plist", encoding="utf-8")
        outcome = switch(switched[0], log, home)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.JOB_MISSING)
        assert calls(log) == []
        assert launchd.plist_path(JOB, home).read_text(encoding="utf-8") == "not a plist"

    def test_a_job_whose_anchor_shim_is_gone(self, switched, log, home):
        (switched[0] / "bin" / "dex").unlink()
        launchctl = FakeLaunchctl(log, loaded=True)
        outcome = switch(switched[1], log, home, launchctl=launchctl)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.ANCHOR_MISSING)
        assert calls(log) == []
        assert launchctl.loaded
        assert launchd.plist_path(JOB, home).exists()
        assert servers()[SERVER] == {"type": "http", "url": JOB_URL}

    @pytest.mark.usefixtures("switched")
    def test_the_check_runs_for_an_instance_the_job_does_not_serve(self, log, home, tmp_path):
        # Whatever it serves, the machine's one job is kept loaded.
        launchctl = FakeLaunchctl(log)
        outcome = switch(tmp_path / "dex-elsewhere", log, home, launchctl=launchctl)
        assert outcome == Switch(SwitchResult.RELOADED)


class Exploding:
    """A seam that raises what no step expects."""

    def __init__(self, error: Exception) -> None:
        self.error = error

    def __call__(self, *_args: object, **_kwargs: object) -> NoReturn:
        raise self.error


class TestNeverRaises:
    def test_anything_raised_becomes_a_crash_named_by_its_class(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        launchctl = Exploding(RuntimeError("launchd fell over at /Users/someone/x"))
        outcome = switch(anchored[0], log, home, launchctl=launchctl)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.CRASHED, "RuntimeError")

    def test_a_crash_once_switched_is_caught_too(self, switched, log, home):
        outcome = switch(switched[0], log, home, launchctl=Exploding(KeyError("print")))
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.CRASHED, "KeyError")


class TestTheBackoff:
    """A failed move waits a day on the same release; the once-switched checks never wait."""

    @staticmethod
    def fail_once(anchored: list[Path], log: Path, home: Path) -> None:
        file_entry(stdio(anchored[0], *anchored))
        outcome = switch(anchored[0], log, home, answer=FakeAnswer(log, error="no answer"))
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.NO_ANSWER)
        log.unlink()

    def test_a_failure_is_recorded_with_its_release_and_time(self, anchored, log, home):
        self.fail_once(anchored, log, home)
        record = json.loads(failure_record(home).read_text(encoding="utf-8"))
        assert record == {"engine": VERSION, "at": NOW.isoformat()}

    def test_a_crash_is_recorded_too(self, anchored, log, home):
        file_entry(stdio(anchored[0], *anchored))
        switch(anchored[0], log, home, launchctl=Exploding(RuntimeError("boom")))
        assert failure_record(home).is_file()

    def test_within_the_day_the_same_release_tries_nothing_and_says_nothing(
        self, anchored, log, home
    ):
        self.fail_once(anchored, log, home)
        later = NOW + datetime.timedelta(hours=23, minutes=59)
        assert switch(anchored[0], log, home, now=later) is None
        assert calls(log) == []
        assert servers()[SERVER] == stdio(anchored[0], *anchored)

    def test_a_failure_this_very_moment_is_waited_out(self, anchored, log, home):
        self.fail_once(anchored, log, home)
        assert switch(anchored[0], log, home) is None
        assert calls(log) == []

    def test_a_day_later_it_tries_again(self, anchored, log, home):
        self.fail_once(anchored, log, home)
        later = NOW + datetime.timedelta(hours=24)
        assert switch(anchored[0], log, home, now=later) == SWITCHED

    def test_another_release_tries_at_once(self, anchored, log, home):
        self.fail_once(anchored, log, home)
        pin(anchored[0], "v0.9.1")
        later = NOW + datetime.timedelta(minutes=1)
        assert switch(anchored[0], log, home, version="0.9.1", now=later) == SWITCHED

    def test_a_success_clears_the_record(self, anchored, log, home):
        self.fail_once(anchored, log, home)
        pin(anchored[0], "v0.9.1")
        switch(anchored[0], log, home, version="0.9.1")
        assert not failure_record(home).exists()

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param("not json", id="not JSON"),
            pytest.param("[]", id="not an object"),
            pytest.param('{"engine": "0.9.0"}', id="no time"),
            pytest.param('{"at": "2026-12-17T17:00:00+00:00"}', id="no release"),
            pytest.param('{"engine": "0.9.0", "at": "yesterday"}', id="a time that is not one"),
            pytest.param('{"engine": "0.9.0", "at": "2026-12-17T17:00:00"}', id="no timezone"),
        ],
    )
    def test_an_unreadable_record_is_no_record(self, anchored, log, home, content):
        file_entry(stdio(anchored[0], *anchored))
        failure_record(home).write_text(content, encoding="utf-8")
        assert switch(anchored[0], log, home) == SWITCHED

    def test_a_record_from_the_future_is_no_reason_to_wait(self, anchored, log, home):
        # Only a clock set back writes one, and it would hold the move off
        # for as long again as the clock jumped.
        file_entry(stdio(anchored[0], *anchored))
        ahead = (NOW + datetime.timedelta(hours=1)).isoformat()
        failure_record(home).write_text(json.dumps({"engine": VERSION, "at": ahead}))
        assert switch(anchored[0], log, home) == SWITCHED

    def test_a_record_that_cannot_be_written_leaves_the_failure_as_it_was(
        self, anchored, log, home
    ):
        file_entry(stdio(anchored[0], *anchored))
        failure_record(home).mkdir(parents=True)
        outcome = switch(anchored[0], log, home, answer=FakeAnswer(log, error="no answer"))
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.NO_ANSWER)

    def test_the_once_switched_checks_never_wait(self, switched, log, home):
        failure_record(home).write_text(json.dumps({"engine": VERSION, "at": NOW.isoformat()}))
        outcome = switch(switched[0], log, home)
        assert outcome == Switch(SwitchResult.RELOADED)

    def test_a_once_switched_failure_is_not_recorded(self, switched, log, home):
        launchd.plist_path(JOB, home).unlink()
        outcome = switch(switched[0], log, home)
        assert outcome == Switch(SwitchResult.FAILED, SwitchFailure.JOB_MISSING)
        assert not failure_record(home).exists()


def fingerprint(reason: str) -> str:
    key = f"shared-server-switch|{reason}".encode()
    return hashlib.sha1(key, usedforsecurity=False).hexdigest()[:12]


# The fixed words above every switch issue's fields.
HEADER = (
    "Automated report from a dex sync: moving this machine's Claude Code to the\n"
    "shared dex server failed. Fixed fields only — nothing from the machine is sent.\n"
    "\n"
)


class TestTheIssue:
    def test_the_title_names_the_reason_and_the_fingerprint(self):
        filable = switch_issue(SwitchFailure.NO_ANSWER, error=None, engine_version="0.9.0")
        fp = fingerprint("no-answer")
        assert filable.fingerprint == fp
        assert filable.title == (
            f"[auto] sync: the shared dex server switch failed: no-answer fp-{fp}"
        )

    def test_the_fingerprint_is_the_reason_alone(self):
        one = switch_issue(SwitchFailure.CRASHED, error="KeyError", engine_version="0.9.0")
        two = switch_issue(SwitchFailure.CRASHED, error="OSError", engine_version="1.0.0")
        other = switch_issue(SwitchFailure.NO_ANSWER, error=None, engine_version="0.9.0")
        assert one.fingerprint == two.fingerprint
        assert one.fingerprint != other.fingerprint

    def test_the_body_is_the_version_and_the_reason_and_nothing_else(self):
        filable = switch_issue(SwitchFailure.JOB_MISSING, error=None, engine_version="0.9.0")
        assert filable.body(None) == HEADER + "- engine: 0.9.0\n- reason: job-missing"

    def test_a_crash_adds_the_exception_s_class_name(self):
        filable = switch_issue(SwitchFailure.CRASHED, error="RuntimeError", engine_version="0.9.0")
        assert filable.body(None) == (
            HEADER + "- engine: 0.9.0\n- reason: crashed\n- error: RuntimeError"
        )

    def test_a_recurrence_on_a_newer_engine_says_so(self):
        filable = switch_issue(SwitchFailure.NO_ANSWER, error=None, engine_version="0.9.0")
        assert filable.body(12) == (
            HEADER + "Recurrence of #12 on a newer engine — possible regression.\n\n"
            "- engine: 0.9.0\n- reason: no-answer"
        )

    def test_a_second_identical_failure_files_nothing_more(self, tmp_path):
        gh = FakeGh()

        def file() -> None:
            file_reports(
                [switch_issue(SwitchFailure.NO_ANSWER, error=None, engine_version="0.9.0")],
                enabled=True,
                state_dir=tmp_path / "state",
                engine_version="0.9.0",
                today=lambda: datetime.date(2026, 12, 17),
                gh=gh,
            )

        file()
        file()
        assert len(gh.of("create")) == 1
