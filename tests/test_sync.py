"""Tests for sync.py: pin flow, re-exec seams, migrations-first, template sync."""

import datetime
import functools
import hashlib
import json
import shutil
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import NoReturn

import pytest

from dex_engine.directives import DirectiveError, append_done
from dex_engine.directives import log_path as directives_log
from dex_engine.migrations import AppliedMigration, log_path, read_applied
from dex_engine.pipeline.types import Instance, MigrationReport, Skipped
from dex_engine.render import surfaces
from dex_engine.serve import launchd
from dex_engine.serve.connect import Switch, SwitchFailure, SwitchResult, switch_code, switch_issue
from dex_engine.sync import (
    PIN_FILE,
    Refresh,
    Release,
    ReleaseChannel,
    ReleaseCheckError,
    SyncResult,
    build_parser,
    main,
    read_pin,
    read_pin_commit,
    release_tags,
    run_sync,
    sync,
    write_pin,
)
from tests.directives.conftest import make_directive
from tests.pipeline.test_issues import FakeGh

RUNNING = "0.1.0"
TODAY = datetime.date(2026, 8, 20)
NOW = datetime.datetime(2026, 8, 20, 8, 0, 0, 500000, tzinfo=datetime.UTC)
SEED_LENS = (Path(__file__).resolve().parent.parent / "instance" / "lens.md").read_text(
    encoding="utf-8"
)
FILLED_LENS = "# dex-coffee\n\n## Reads for\nBrewing technique, recipes and gear.\n"
CLAUDE_MD = "# dex instance\n\n@.claude/dex-contract.md\n"
OLD_CLAUDE_MD = "# dex-coffee\n\n@.claude/dex-contract.md\n\n## In scope\n\n- brewing\n"


def fixed_today() -> datetime.date:
    return TODAY


def fixed_now() -> datetime.datetime:
    return NOW


def _sha(seed: str) -> str:
    return hashlib.sha1(seed.encode(), usedforsecurity=False).hexdigest()


def commit_for(tag: str) -> str:
    """The commit a tag's peeled line names in a :func:`listing_for` listing."""
    return _sha(f"commit:{tag}")


def listing_for(*tags: str) -> str:
    """A ``git ls-remote --tags`` listing of annotated tags.

    Each tag's own line names its tag object and its ``^{}`` line the commit
    — two different hashes, as a real listing has them.
    """
    lines = []
    for tag in tags:
        lines.append(f"{_sha(f'tag:{tag}')}\trefs/tags/{tag}")
        lines.append(f"{commit_for(tag)}\trefs/tags/{tag}^{{}}")
    return "\n".join(lines) + "\n"


def pin_text(inst: Instance) -> str | None:
    path = inst.root / PIN_FILE
    return path.read_text() if path.exists() else None


def make_channel(listing: str = "", *, fail: bool = False):
    calls: dict[str, list] = {"ls": [], "exec": []}

    def ls_remote(url: str) -> str:
        calls["ls"].append(url)
        if fail:
            raise ReleaseCheckError("offline")
        return listing

    def execute(argv: list[str]) -> None:
        calls["exec"].append(argv)

    channel = ReleaseChannel(
        repo_url="https://example.test/dex", ls_remote=ls_remote, execute=execute
    )
    return channel, calls


@pytest.fixture(autouse=True)
def _nowhere_near_the_real_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point HOME, and Claude Code's config, at the tmp tree for every test in this file.

    The report's chat-connection check reads the desktop app's config
    through ``Path.home()`` and Claude Code's through ``CLAUDE_CONFIG_DIR``,
    and the switch to the shared server acts on what Claude Code's says;
    unpinned, a maintainer's own connected mac would decide what these
    assertions see.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))


@pytest.fixture
def template(tmp_path: Path) -> Path:
    tpl = tmp_path / "template"
    references = tpl / "skills" / "dex-run" / "references"
    references.mkdir(parents=True)
    (tpl / "skills" / "dex-run" / "SKILL.md").write_text("run skill\n")
    (references / "ingest-item.md").write_text("reference\n")
    (tpl / "skills" / "dex-query").mkdir()
    (tpl / "skills" / "dex-query" / "SKILL.md").write_text("query skill\n")
    (tpl / "dex-contract.md").write_text("contract\n")
    (tpl / "CLAUDE.md").write_text(CLAUDE_MD)
    (tpl / "dex").write_text("#!/bin/sh\nshim\n")
    (tpl / "gitattributes").write_text("state/*.jsonl merge=union\n")
    (tpl / "lens.md").write_text(SEED_LENS)
    return tpl


@pytest.fixture
def inst(tmp_path: Path) -> Instance:
    """An instance root that states its lens, as every healthy instance does."""
    root = tmp_path / "instance"
    root.mkdir()
    (root / "lens.md").write_text(FILLED_LENS)
    return Instance(root=root)


def run(inst, channel, template, **kwargs):
    result, echoes = drive(inst, channel, template, **kwargs)
    return None if result is None else result.report, echoes


def drive(inst, channel, template, **kwargs) -> tuple[SyncResult | None, list[str]]:
    echoes: list[str] = []
    result = run_sync(
        inst,
        running_version=kwargs.pop("running_version", RUNNING),
        today=fixed_today,
        now=fixed_now,
        channel=channel,
        echo=echoes.append,
        template=template,
        **kwargs,
    )
    return result, echoes


class TestParser:
    def test_no_flags_needed(self):
        args = build_parser().parse_args([])
        assert args.previous_pin is None

    def test_previous_pin_flag(self):
        args = build_parser().parse_args(["--previous-pin", "v0.1.0"])
        assert args.previous_pin == "v0.1.0"

    def test_typoed_flags_are_loud_not_ignored(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["--prev-pin", "v0.1.0"])


def versions(releases: list[Release]) -> dict[str, tuple[int, ...]]:
    return {release.tag: release.version for release in releases}


class TestReleaseTags:
    def test_parses_version_tags_and_collapses_peeled_refs(self):
        tags = release_tags(listing_for("v0.1.0", "v0.2.0"))
        assert versions(tags) == {"v0.1.0": (0, 1, 0), "v0.2.0": (0, 2, 0)}

    def test_commit_is_the_peeled_line_never_the_tag_object(self):
        tags = release_tags(listing_for("v0.1.0", "v0.2.0"))
        assert {release.tag: release.commit for release in tags} == {
            "v0.1.0": commit_for("v0.1.0"),
            "v0.2.0": commit_for("v0.2.0"),
        }

    def test_peeled_line_wins_whatever_order_the_listing_has(self):
        peeled = f"{commit_for('v0.1.0')}\trefs/tags/v0.1.0^{{}}"
        own = f"{_sha('tag:v0.1.0')}\trefs/tags/v0.1.0"
        first, second = release_tags(f"{peeled}\n{own}\n{listing_for('v0.2.0')}")
        assert first.commit == commit_for("v0.1.0")
        assert second.tag == "v0.2.0"  # the own line is skipped, not the rest of the listing

    def test_lightweight_tag_names_its_commit_on_its_own_line(self):
        listing = f"{commit_for('v0.1.0')}\trefs/tags/v0.1.0\n"
        assert release_tags(listing) == [Release("v0.1.0", (0, 1, 0), commit_for("v0.1.0"))]

    def test_non_release_tags_are_ignored(self):
        listing = listing_for("inbox", "v0.1.0", "some-experiment")
        assert versions(release_tags(listing)) == {"v0.1.0": (0, 1, 0)}

    def test_blank_and_foreign_lines_are_skipped_not_terminal(self):
        head = f"{_sha('head')}\trefs/heads/main"
        listing = f"\n{head}\n\n{listing_for('v0.1.0')}\n{listing_for('v0.2.0')}"
        assert versions(release_tags(listing)) == {"v0.1.0": (0, 1, 0), "v0.2.0": (0, 2, 0)}

    def test_unprefixed_versions_are_releases_too(self):
        assert versions(release_tags(listing_for("0.3.1"))) == {"0.3.1": (0, 3, 1)}

    def test_empty_listing(self):
        assert release_tags("") == []


class TestPinFile:
    def test_tag_and_commit_round_trip(self, inst):
        write_pin(inst.root, "v0.1.2", commit_for("v0.1.2"))
        assert pin_text(inst) == f"v0.1.2 {commit_for('v0.1.2')}\n"
        assert read_pin(inst.root) == "v0.1.2"
        assert read_pin_commit(inst.root) == commit_for("v0.1.2")

    def test_tag_alone_round_trips(self, inst):
        write_pin(inst.root, "v0.1.2")
        assert pin_text(inst) == "v0.1.2\n"
        assert read_pin(inst.root) == "v0.1.2"
        assert read_pin_commit(inst.root) is None

    def test_absent_and_empty_read_as_unpinned(self, inst):
        assert read_pin(inst.root) is None
        assert read_pin_commit(inst.root) is None
        (inst.root / PIN_FILE).write_text("\n")
        assert read_pin(inst.root) is None
        assert read_pin_commit(inst.root) is None

    def test_hand_edited_whitespace_reads_like_the_shim_reads_it(self, inst):
        (inst.root / PIN_FILE).write_bytes(b"  v0.1.2 \t" + commit_for("v0.1.2").encode() + b"\r\n")
        assert read_pin(inst.root) == "v0.1.2"
        assert read_pin_commit(inst.root) == commit_for("v0.1.2")


class TestBootstrap:
    def test_first_tag_aware_sync_pins_its_own_release(self, inst, template):
        channel, calls = make_channel(listing_for("v0.1.0"))
        report, _ = run(inst, channel, template)
        assert pin_text(inst) == f"v0.1.0 {commit_for('v0.1.0')}\n"
        assert calls["exec"] == []
        assert "## Sync — engine pinned at v0.1.0" in report
        assert "first tag-aware sync" in report

    def test_bootstrap_runs_migrations_and_template_sync(self, inst, template):
        channel, _ = make_channel(listing_for("v0.1.0"))
        report, _ = run(inst, channel, template)
        assert read_applied(log_path(inst.root)) == set(range(1, 22))
        assert (inst.root / "bin" / "dex").read_text() == "#!/bin/sh\nshim\n"
        assert (inst.root / ".gitattributes").exists()
        assert "### Migrations applied — 21" in report

    def test_unreleased_newer_engine_stays_unpinned(self, inst, template):
        channel, calls = make_channel(listing_for("v0.1.0"))
        report, _ = run(inst, channel, template, running_version="0.2.0")
        assert read_pin(inst.root) is None
        assert calls["exec"] == []
        assert "engine unpinned" in report
        assert "left unpinned until it is released" in report

    def test_bootstrap_across_a_major_announces_loudly(self, inst, template):
        channel, _ = make_channel(listing_for("v1.0.0"))
        _, echoes = run(inst, channel, template)
        assert "MAJOR ENGINE UPGRADE: unpinned, engine 0.1.0 → v1.0.0" in echoes
        assert any("(currently unpinned, engine 0.1.0)" in line for line in echoes)

    def test_bootstrap_minor_bump_is_not_announced_as_major(self, inst, template):
        channel, _ = make_channel(listing_for("v0.2.0"))
        _, echoes = run(inst, channel, template)
        assert not any("MAJOR" in line for line in echoes)
        assert any("v0.2.0 available (currently unpinned, engine 0.1.0)" in line for line in echoes)

    def test_pinned_but_remote_lists_no_releases_is_a_note(self, inst, template):
        write_pin(inst.root, "v0.1.0")
        channel, calls = make_channel("")
        report, _ = run(inst, channel, template)
        assert calls["exec"] == []
        assert "pinned v0.1.0, but the remote lists no release tags" in report
        assert "check the remote" in report


class TestBumpAndReexec:
    def test_newer_release_bumps_pin_then_reexecs(self, inst, template):
        write_pin(inst.root, "v0.1.0")
        channel, calls = make_channel(listing_for("v0.1.0", "v0.1.2"))
        report, echoes = run(inst, channel, template)
        assert report is None  # re-exec'd; the new process renders the report
        assert read_pin(inst.root) == "v0.1.2"
        assert read_pin_commit(inst.root) == commit_for("v0.1.2")
        assert calls["exec"] == [
            [
                "uvx",
                "--python",
                "3.14",
                "--from",
                "git+https://example.test/dex@v0.1.2",
                "dex-sync",
                "--previous-pin",
                "v0.1.0",
            ]
        ]
        assert any("v0.1.2 available (currently v0.1.0)" in line for line in echoes)

    def test_reexec_happens_before_migrations_and_template_sync(self, inst, template):
        # Steps 3-5 must run on the NEW code — nothing may touch state first.
        write_pin(inst.root, "v0.1.0")
        channel, _ = make_channel(listing_for("v0.2.0"))
        run(inst, channel, template)
        assert not log_path(inst.root).exists()
        assert not (inst.root / "bin" / "dex").exists()

    def test_tag_ordering_is_numeric_never_lexicographic(self, inst, template):
        # "0.10.0" > "0.9.1" is False as strings — the bump must compare tuples.
        write_pin(inst.root, "v0.9.1")
        channel, calls = make_channel(listing_for("v0.9.1", "v0.10.0"))
        run(inst, channel, template)
        assert read_pin(inst.root) == "v0.10.0"
        assert len(calls["exec"]) == 1

    def test_bootstrap_with_newer_release_pins_and_reexecs(self, inst, template):
        channel, calls = make_channel(listing_for("v0.1.2"))
        report, _ = run(inst, channel, template)
        assert report is None
        assert pin_text(inst) == f"v0.1.2 {commit_for('v0.1.2')}\n"
        assert calls["exec"] == [
            [
                "uvx",
                "--python",
                "3.14",
                "--from",
                "git+https://example.test/dex@v0.1.2",
                "dex-sync",
            ]
        ]

    def test_major_upgrade_announces_loudly_and_still_applies(self, inst, template):
        write_pin(inst.root, "v0.9.3")
        channel, calls = make_channel(listing_for("v0.9.3", "v1.0.0"))
        report, echoes = run(inst, channel, template)
        assert report is None
        assert read_pin(inst.root) == "v1.0.0"
        assert len(calls["exec"]) == 1
        assert any("MAJOR ENGINE UPGRADE" in line for line in echoes)

    def test_minor_bump_is_not_announced_as_major(self, inst, template):
        write_pin(inst.root, "v0.1.0")
        channel, _ = make_channel(listing_for("v0.1.1"))
        _, echoes = run(inst, channel, template)
        assert not any("MAJOR" in line for line in echoes)


class TestResume:
    """A bump re-executes whatever the caller is, not always dex-sync."""

    @staticmethod
    def resumed(inst, template, *, latest: str = "v0.1.2", **kwargs) -> list[str]:
        """The command the re-exec runs at the new tag, past uvx's own arguments."""
        channel, calls = make_channel(listing_for(latest))
        result, _ = drive(inst, channel, template, **kwargs)
        assert result is None
        [argv] = calls["exec"]
        head = ["uvx", "--python", "3.14", "--from", f"git+https://example.test/dex@{latest}"]
        assert argv[: len(head)] == head
        return argv[len(head) :]

    def test_another_entry_point_resumes_with_its_arguments_and_the_old_pin(self, inst, template):
        write_pin(inst.root, "v0.1.0")
        resumed = self.resumed(inst, template, resume=("dex-run", "--check"))
        assert resumed == ["dex-run", "--check", "--previous-pin", "v0.1.0"]

    def test_a_major_bump_resumes_it_the_same_way(self, inst, template):
        write_pin(inst.root, "v0.9.3")
        resumed = self.resumed(inst, template, latest="v1.0.0", resume=("dex-run", "--check"))
        assert resumed == ["dex-run", "--check", "--previous-pin", "v0.9.3"]
        assert read_pin(inst.root) == "v1.0.0"

    def test_an_unpinned_instance_resumes_it_with_its_arguments_alone(self, inst, template):
        assert self.resumed(inst, template, resume=("dex-run", "--check")) == ["dex-run", "--check"]


class TestSyncResult:
    """The facts behind the report, as the caller driving a sync in process reads them."""

    @pytest.fixture(autouse=True)
    def _no_chat_client_here(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Keep a `claude` on the developer's own PATH out of the chat connection's answer."""
        empty = tmp_path / "empty-bin"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))
        monkeypatch.setattr(sys, "platform", "linux")

    @staticmethod
    def result(inst, template, *, listing: str = "", **kwargs) -> SyncResult:
        kwargs.setdefault("migrate", lambda _root: [])
        kwargs.setdefault("shipped", [])
        kwargs.setdefault("switch", lambda _root, **_seams: None)
        channel, _ = make_channel(listing)
        result, _ = drive(inst, channel, template, **kwargs)
        assert result is not None
        return result

    def test_a_quiet_sync_holds_nothing_but_the_pin(self, inst, template):
        sync(inst.root, template=template)
        write_pin(inst.root, "v0.2.0", commit_for("v0.2.0"))
        result = self.result(inst, template, listing=listing_for("v0.2.0"))
        assert result == SyncResult(
            report=result.report,
            pin="v0.2.0",
            previous_pin=None,
            applied=(),
            directives=(),
            instructions_changed=False,
            instructions=(),
            lens_note=None,
            connect_gaps=(),
            switch=None,
            notes=(),
        )
        assert result.report.startswith("## Sync — engine pinned at v0.2.0")

    def test_a_release_check_that_did_not_answer_says_why(self, inst, template):
        channel, _ = make_channel(fail=True)
        result, _ = drive(inst, channel, template, shipped=[], switch=lambda _root, **_seams: None)
        assert result is not None
        assert result.release_check is not None
        assert result.release_check.startswith("release check failed (offline)")
        assert result.release_check in result.notes

    def test_a_remote_that_lists_no_release_is_said_as_an_unsettled_check(self, inst, template):
        write_pin(inst.root, "v0.2.0", commit_for("v0.2.0"))
        result = self.result(inst, template, listing="")
        assert result.release_check == (
            "pinned v0.2.0, but the remote lists no release tags — pin left alone; check the remote"
        )

    def test_what_held_claude_md_and_what_filing_a_switch_did_are_told_apart(self, inst, template):
        (inst.root / "CLAUDE.md").write_text("The owner's own.\n")
        result = self.result(
            inst,
            template,
            uncommitted=lambda _path: "it has uncommitted changes",
            switch=lambda _root, **_seams: Switch(SwitchResult.FAILED, SwitchFailure.NO_ANSWER),
            gh=FakeGh(),
        )
        assert result.held is not None
        assert result.held.startswith("left CLAUDE.md untouched: it has uncommitted changes")
        [filing] = result.filing
        assert filing.startswith("filed engine issue #7")
        assert {result.held, filing} <= set(result.notes)

    def test_the_pin_is_the_one_this_sync_settled_on(self, inst, template):
        result = self.result(inst, template, listing=listing_for("v0.1.0"), running_version="0.1.0")
        assert result.pin == "v0.1.0"

    def test_a_resumed_sync_names_the_pin_it_moved_from(self, inst, template):
        write_pin(inst.root, "v0.2.0")
        result = self.result(inst, template, previous_pin="v0.1.0")
        assert (result.previous_pin, result.pin) == ("v0.1.0", "v0.2.0")

    def test_applied_migrations_keep_what_they_skipped_and_found_odd(self, inst, template):
        applied = AppliedMigration(
            number=4,
            intent="re-key the ledger",
            report=MigrationReport(
                skipped=[Skipped(what="state/passes.jsonl", why="a torn line")],
                anomalies=["two items claim one unit"],
            ),
        )
        assert self.result(inst, template, migrate=lambda _root: [applied]).applied == (applied,)

    def test_pending_directives_are_named_in_order(self, inst, template):
        first, second = make_directive(1), make_directive(2)
        assert self.result(inst, template, shipped=[first, second]).directives == (first, second)

    def test_written_instructions_are_paths_and_other_machinery_is_not_among_them(
        self, inst, template
    ):
        sync(inst.root, template=template)
        skill = ".claude/skills/dex-run/SKILL.md"
        for rel in (skill, ".claude/dex-contract.md", "bin/dex"):
            (inst.root / rel).write_text("the previous release's text\n")
        result = self.result(inst, template)
        assert result.instructions_changed is True
        assert result.instructions == (skill, ".claude/dex-contract.md")

    def test_a_removed_instruction_file_is_a_change_with_nothing_to_read(self, inst, template):
        sync(inst.root, template=template)
        (inst.root / ".claude/skills/dex-run/references/old.md").write_text("stale\n")
        result = self.result(inst, template)
        assert result.instructions_changed is True
        assert result.instructions == ()

    def test_the_lens_note_is_carried(self, inst, template):
        inst.lens_path.write_text(SEED_LENS)
        note = self.result(inst, template).lens_note
        assert note is not None
        assert "placeholder text" in note

    def test_the_connect_gaps_are_carried(self, inst, template, tmp_path, monkeypatch):
        TestChatConnection.desktop_config(tmp_path, monkeypatch, {})
        gaps = self.result(inst, template).connect_gaps
        assert gaps == ({"client": "desktop", "gap": "unconnected"},)

    def test_the_switch_is_carried(self, inst, template):
        switched = Switch(SwitchResult.SWITCHED)
        result = self.result(inst, template, switch=lambda _root, **_seams: switched)
        assert result.switch == switched

    def test_the_notes_are_the_reports(self, inst, template):
        sync(inst.root, template=template)
        (inst.root / "bin" / "dex").write_text("the previous release's text\n")
        result = self.result(inst, template)
        assert "refreshed: bin/dex" in result.notes
        assert all(note in result.report for note in result.notes)


class TestSteadyStateAndEdges:
    def test_pin_at_latest_proceeds_without_exec(self, inst, template):
        write_pin(inst.root, "v0.2.0", commit_for("v0.2.0"))
        channel, calls = make_channel(listing_for("v0.1.0", "v0.2.0"))
        report, _ = run(inst, channel, template)
        assert calls["exec"] == []
        assert "## Sync — engine pinned at v0.2.0" in report

    def test_pin_at_latest_without_a_commit_gains_one(self, inst, template):
        # Written by a sync from before commits were recorded.
        write_pin(inst.root, "v0.2.0")
        channel, calls = make_channel(listing_for("v0.1.0", "v0.2.0"))
        report, _ = run(inst, channel, template)
        assert calls["exec"] == []
        assert pin_text(inst) == f"v0.2.0 {commit_for('v0.2.0')}\n"
        assert "pin now records v0.2.0's commit" in report
        assert "review + commit the refreshed files and the pin" in report

    def test_pin_with_the_wrong_commit_follows_the_tag(self, inst, template):
        write_pin(inst.root, "v0.2.0", "0" * 40)
        channel, _ = make_channel(listing_for("v0.2.0"))
        report, _ = run(inst, channel, template)
        assert read_pin_commit(inst.root) == commit_for("v0.2.0")
        assert "pin now records v0.2.0's commit" in report

    def test_pin_with_its_commit_is_left_byte_identical(self, inst, template):
        write_pin(inst.root, "v0.2.0", commit_for("v0.2.0"))
        channel, _ = make_channel(listing_for("v0.2.0"))
        run(inst, channel, template)  # first sync lays down the machinery
        before = pin_text(inst)
        report, _ = run(inst, channel, template)
        assert pin_text(inst) == before
        assert "pin now records" not in report
        assert "review + commit" not in report

    def test_pin_ahead_of_latest_is_left_alone(self, inst, template):
        write_pin(inst.root, "v0.3.0")
        channel, calls = make_channel(listing_for("v0.2.0"))
        report, _ = run(inst, channel, template)
        assert calls["exec"] == []
        assert pin_text(inst) == "v0.3.0\n"
        assert "## Sync — engine pinned at v0.3.0" in report

    def test_no_releases_yet_runs_unpinned(self, inst, template):
        channel, calls = make_channel("")
        report, _ = run(inst, channel, template)
        assert read_pin(inst.root) is None
        assert calls["exec"] == []
        assert "engine unpinned" in report
        assert "no release tags on the remote yet" in report
        # Migrations + template sync still ran (pre-first-tag mode).
        assert read_applied(log_path(inst.root)) == set(range(1, 22))
        assert (inst.root / "bin" / "dex").exists()

    def test_failed_release_check_is_a_note_not_a_dead_instance(self, inst, template):
        write_pin(inst.root, "v0.1.0")
        channel, _ = make_channel(fail=True)
        report, _ = run(inst, channel, template)
        assert pin_text(inst) == "v0.1.0\n"  # no listing, so no commit to record
        assert "release check failed (offline)" in report
        assert (inst.root / "bin" / "dex").exists()

    def test_garbage_pin_is_loud(self, inst, template):
        (inst.root / PIN_FILE).write_text("not-a-tag\n")
        channel, _ = make_channel(listing_for("v0.1.0"))
        with pytest.raises(ValueError, match="not a release tag"):
            run(inst, channel, template)

    def test_previous_pin_shows_the_bump_in_the_report(self, inst, template):
        write_pin(inst.root, "v0.1.2")
        channel, _ = make_channel(listing_for("v0.1.2"))
        report, _ = run(inst, channel, template, previous_pin="v0.1.0")
        assert "## Sync — pin bumped v0.1.0 → v0.1.2" in report
        assert "MAJOR" not in report

    def test_previous_pin_across_a_major_announces_loudly_in_the_report(self, inst, template):
        # The pre-exec echo dies with the process that execvp'd away; the
        # post-re-exec report is where the major reaches the owner.
        write_pin(inst.root, "v1.0.0")
        channel, _ = make_channel(listing_for("v1.0.0"))
        report, _ = run(inst, channel, template, previous_pin="v0.9.3")
        assert "## Sync — MAJOR upgrade v0.9.3 → v1.0.0" in report
        assert "MAJOR ENGINE UPGRADE" in report


class TestMigrationsInTheFlow:
    def test_migrations_run_before_template_sync(self, inst, template):
        seen: list[bool] = []

        def migrate(root: Path):
            seen.append((root / "bin" / "dex").exists())
            return []

        channel, _ = make_channel(listing_for("v0.1.0"))
        run(inst, channel, template, migrate=migrate)
        assert seen == [False]  # state work happened before any template write

    def test_migration_reports_render_on_the_sync_report(self, inst, template):
        applied = [
            AppliedMigration(
                number=1,
                intent="renames",
                report=MigrationReport(
                    actions=["ledger: 3 line(s) translated"],
                    skipped=[Skipped(what="ledger line 7", why="unknown field(s) ['x']")],
                    anomalies=[],
                ),
            )
        ]
        channel, _ = make_channel(listing_for("v0.1.0"))
        report, _ = run(inst, channel, template, migrate=lambda _root: applied)
        assert "- **migration 1** — renames" in report
        assert "ledger: 3 line(s) translated" in report
        assert "**Repair with judgment** — 1 skipped" in report
        assert "ledger line 7" in report


class TestDirectivesInTheReport:
    def test_pending_directives_are_listed_with_their_intents(self, inst, template):
        append_done(directives_log(inst.root), number=1, engine=RUNNING, date=TODAY)
        shipped = [
            make_directive(1, intent="done on another machine"),
            make_directive(2, intent="rehome the scope"),
            make_directive(3, intent="rewrite the readme"),
        ]
        channel, _ = make_channel(listing_for("v0.1.0"))
        report, _ = run(inst, channel, template, migrate=lambda _root: [], shipped=shipped)
        assert "### Directives pending — 2" in report
        assert "- **directive 2** — rehome the scope\n- **directive 3** — rewrite the readme" in (
            report
        )
        assert "done on another machine" not in report
        assert "- **directive 3** — rewrite the readme\n\n**Machinery changes**" in report

    def test_nothing_pending_is_no_section_at_all(self, inst, template):
        append_done(directives_log(inst.root), number=1, engine=RUNNING, date=TODAY)
        channel, _ = make_channel(listing_for("v0.1.0"))
        report, _ = run(
            inst, channel, template, migrate=lambda _root: [], shipped=[make_directive(1)]
        )
        assert "Directives pending" not in report

    def test_an_engine_shipping_nothing_has_no_section(self, inst, template):
        channel, _ = make_channel(listing_for("v0.1.0"))
        report, _ = run(inst, channel, template, migrate=lambda _root: [], shipped=[])
        assert "Directives pending" not in report

    def test_the_pending_set_is_read_after_migrations(self, inst, template):
        def migrate(root: Path):
            append_done(directives_log(root), number=1, engine=RUNNING, date=TODAY)
            return []

        channel, _ = make_channel(listing_for("v0.1.0"))
        report, _ = run(inst, channel, template, migrate=migrate, shipped=[make_directive(1)])
        assert "Directives pending" not in report

    def test_a_corrupt_directives_log_fails_sync_naming_it(self, inst, template):
        directives_log(inst.root).parent.mkdir(parents=True)
        directives_log(inst.root).write_text("{torn\n")
        channel, _ = make_channel(listing_for("v0.1.0"))
        with pytest.raises(DirectiveError, match=r"directives\.jsonl:1"):
            run(inst, channel, template, migrate=lambda _root: [], shipped=[make_directive(1)])


class TestLensInTheReport:
    """The report carries the lens note, so it shows before any work; no lens is no line."""

    def report(self, inst, template) -> str:
        channel, _ = make_channel(listing_for("v0.1.0"))
        report, _ = run(inst, channel, template, migrate=lambda _root: [], shipped=[])
        assert report is not None
        return report

    def lens_line(self, inst, template) -> str:
        lines = self.report(inst, template).split("\n")
        return next((line for line in lines if line.startswith("**Lens note**")), "")

    def test_a_filled_lens_is_no_line_at_all(self, inst, template):
        assert self.lens_line(inst, template) == ""

    @pytest.mark.parametrize("text", [None, "", "\n  \n"], ids=["missing", "empty", "blank"])
    def test_no_lens_is_a_general_knowledge_dex_and_no_line(self, inst, template, text):
        if text is None:
            (inst.root / "lens.md").unlink()
        else:
            (inst.root / "lens.md").write_text(text)
        assert "lens" not in self.report(inst, template).lower()

    def test_an_unfilled_lens_is_a_note_naming_the_placeholders_left(self, inst, template):
        (inst.root / "lens.md").write_text(
            FILLED_LENS + "\n## Set aside\n<what to look at hardest>\n"
        )
        assert self.lens_line(inst, template) == (
            "**Lens note** — `lens.md` still holds the seed's placeholder text "
            "(`<what to look at hardest>`): until the placeholders are replaced (or the file "
            "deleted), this dex reads as general knowledge; the owner fills in or deletes "
            "`lens.md`, and a session writes it only when the owner asks or a directive's "
            "instructions name it"
        )

    def test_an_unreadable_lens_is_a_note(self, inst, template):
        (inst.root / "lens.md").write_bytes(b"\xff\xfe not text")
        assert self.lens_line(inst, template).startswith(
            "**Lens note** — `lens.md` is unreadable (UnicodeDecodeError): until it can be "
            "read (or the file deleted), this dex reads as general knowledge; "
        )

    def test_the_placeholders_come_from_the_running_template(self, inst, template):
        (template / "lens.md").write_text("<only this prompt>\n")
        (inst.root / "lens.md").write_text("<what to look at hardest>\n")
        assert self.lens_line(inst, template) == ""

    def test_the_bundled_seed_is_read_when_no_template_is_given(self, inst, template, monkeypatch):
        (inst.root / "lens.md").write_text("<only this prompt>\n")
        (template / "lens.md").write_text("<only this prompt>\n")
        monkeypatch.setattr("dex_engine.sync.bundled_template", lambda: template)
        channel, _ = make_channel(listing_for("v0.1.0"))
        report, _ = run(inst, channel, None, migrate=lambda _root: [], shipped=[])
        assert "`<only this prompt>`" in report


class TestTemplateSync:
    def test_copies_skills_recursively_and_machinery(self, inst, template):
        changed = sync(inst.root, template=template).changed
        assert ".claude/skills/dex-run/SKILL.md" in changed
        assert ".claude/skills/dex-run/references/ingest-item.md" in changed
        assert ".claude/skills/dex-query/SKILL.md" in changed
        assert "CLAUDE.md" in changed
        assert ".claude/dex-contract.md" in changed
        assert "bin/dex" in changed
        assert ".gitattributes" in changed
        assert (inst.root / "bin" / "dex").stat().st_mode & 0o111  # executable

    def test_second_sync_changes_nothing(self, inst, template):
        sync(inst.root, template=template)
        assert sync(inst.root, template=template) == Refresh(changed=[])

    def test_sync_ensures_the_cache_directory_exists(self, inst, template):
        # A migrated pre-existing instance never went through the scaffold
        # that creates `cache/`, and the per-item procedure renders every
        # receipt through cache/receipt.json — sync keeps that promise true.
        assert not (inst.root / "cache").exists()
        sync(inst.root, template=template)
        assert (inst.root / "cache").is_dir()
        # Idempotent, harmless on every run — and never a reported change.
        assert sync(inst.root, template=template) == Refresh(changed=[])

    def test_retired_engine_skills_are_removed(self, inst, template):
        retired = inst.root / ".claude" / "skills" / "dex-ingest"
        retired.mkdir(parents=True)
        (retired / "SKILL.md").write_text("stale procedure\n")
        changed = sync(inst.root, template=template).changed
        assert not retired.exists()
        assert "removed .claude/skills/dex-ingest (retired engine skill)" in changed

    def test_retired_skill_symlinks_unlink_without_following(self, inst, template):
        target = inst.root / "elsewhere"
        target.mkdir()
        (target / "SKILL.md").write_text("linked content\n")
        skills = inst.root / ".claude" / "skills"
        skills.mkdir(parents=True)
        (skills / "dex-ingest").symlink_to(target)
        changed = sync(inst.root, template=template).changed
        assert not (skills / "dex-ingest").exists()
        assert (target / "SKILL.md").exists()  # the link's target is untouched
        assert "removed .claude/skills/dex-ingest (retired engine skill)" in changed

    def test_retired_files_inside_a_live_skill_are_removed(self, inst, template):
        # Copy-only sync left a reference file the template dropped loading
        # its stale procedure in every session, forever. A synced dex-*
        # skill mirrors the template exactly.
        sync(inst.root, template=template)
        stale = inst.root / ".claude" / "skills" / "dex-run" / "references" / "old-procedure.md"
        stale.write_text("stale procedure\n")
        changed = sync(inst.root, template=template).changed
        assert not stale.exists()
        assert (
            "removed .claude/skills/dex-run/references/old-procedure.md (retired skill file)"
            in changed
        )
        # The template's own files are untouched by the pruning.
        assert (stale.parent / "ingest-item.md").read_text() == "reference\n"

    def test_a_retired_directory_inside_a_live_skill_is_removed_whole(self, inst, template):
        sync(inst.root, template=template)
        retired = inst.root / ".claude" / "skills" / "dex-run" / "old-references"
        retired.mkdir()
        (retired / "stale.md").write_text("stale\n")
        changed = sync(inst.root, template=template).changed
        assert not retired.exists()
        assert "removed .claude/skills/dex-run/old-references (retired skill file)" in changed

    def test_a_file_grown_into_a_directory_converges_to_the_template(self, inst, template):
        # A release replaced a synced file with a same-named directory; the
        # instance still holds the file. The template is authoritative
        # inside dex-* — without the convergence, mkdir over the standing
        # file killed the whole sync with FileExistsError.
        skill = inst.root / ".claude" / "skills" / "dex-run"
        skill.mkdir(parents=True)
        (skill / "references").write_text("used to be one file\n")
        changed = sync(inst.root, template=template).changed
        assert (skill / "references").is_dir()
        assert (skill / "references" / "ingest-item.md").read_text() == "reference\n"
        assert (
            "removed .claude/skills/dex-run/references (template ships a directory here now)"
            in changed
        )

    def test_a_directory_folded_into_a_file_converges_to_the_template(self, inst, template):
        # The mirror case: the template ships SKILL.md as a file where the
        # instance holds a directory of that name — read_text over it
        # killed the sync just as dead.
        skill = inst.root / ".claude" / "skills" / "dex-run"
        stale = skill / "SKILL.md"
        stale.mkdir(parents=True)
        (stale / "part-one.md").write_text("was split up\n")
        changed = sync(inst.root, template=template).changed
        assert (skill / "SKILL.md").is_file()
        assert (skill / "SKILL.md").read_text() == "run skill\n"
        assert "removed .claude/skills/dex-run/SKILL.md (template ships a file here now)" in changed

    def test_a_shape_change_over_a_symlink_unlinks_without_following(self, inst, template):
        # The template ships SKILL.md as a file; the instance holds a
        # symlink to a directory there. The link is dropped, its target
        # untouched — pruning's own symlink rule.
        target = inst.root / "elsewhere"
        target.mkdir()
        (target / "kept.md").write_text("linked content\n")
        skill = inst.root / ".claude" / "skills" / "dex-run"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").symlink_to(target)
        changed = sync(inst.root, template=template).changed
        assert (skill / "SKILL.md").is_file()
        assert not (skill / "SKILL.md").is_symlink()
        assert (target / "kept.md").exists()  # the link's target is untouched
        assert "removed .claude/skills/dex-run/SKILL.md (template ships a file here now)" in changed

    def test_non_engine_skills_are_never_touched(self, inst, template):
        theirs = inst.root / ".claude" / "skills" / "my-own-skill"
        theirs.mkdir(parents=True)
        (theirs / "SKILL.md").write_text("instance-owned\n")
        sync(inst.root, template=template)
        assert (theirs / "SKILL.md").read_text() == "instance-owned\n"

    def test_a_non_dex_sibling_directory_is_never_pruned(self, inst, template):
        # The mirror binds only the dex-* directories sync owns: a file the
        # template never shipped survives inside an instance-owned skill.
        theirs = inst.root / ".claude" / "skills" / "my-own-skill" / "notes"
        theirs.mkdir(parents=True)
        (theirs / "extra.md").write_text("instance-owned\n")
        sync(inst.root, template=template)
        assert (theirs / "extra.md").read_text() == "instance-owned\n"

    def test_removals_render_on_the_sync_report(self, inst, template):
        retired = inst.root / ".claude" / "skills" / "dex-ingest"
        retired.mkdir(parents=True)
        (retired / "SKILL.md").write_text("stale\n")
        channel, _ = make_channel("")
        report, _ = run(inst, channel, template)
        assert "removed .claude/skills/dex-ingest" in report
        assert "refreshed: removed" not in report

    def test_instance_owned_files_untouched(self, inst, template):
        (inst.root / "README.md").write_text("mine\n")
        (template / "README.md").write_text("# <instance name>\n")
        write_pin(inst.root, "v0.1.0")
        sync(inst.root, template=template)
        assert (inst.root / "README.md").read_text() == "mine\n"
        assert read_pin(inst.root) == "v0.1.0"  # the pin is instance-owned
        assert (inst.root / "lens.md").read_text() == FILLED_LENS

    def test_the_seed_lens_never_reaches_an_instance(self, inst, template):
        # The template ships lens.md as the seed, and the lens is the
        # owner's: sync neither writes one where it is missing nor counts it.
        (inst.root / "lens.md").unlink()
        changed = sync(inst.root, template=template).changed
        assert not (inst.root / "lens.md").exists()
        assert not any("lens" in change for change in changed)

    def test_refreshed_files_appear_in_the_report_notes(self, inst, template):
        channel, _ = make_channel("")
        report, _ = run(inst, channel, template)
        assert "refreshed: bin/dex" in report
        assert "refreshed: CLAUDE.md" in report
        assert "**Machinery changes** — 7" in report
        # Unpinned before and after: the refreshed files alone ask for the commit.
        assert "review + commit the refreshed files and the pin" in report


HELD_UNCOMMITTED = (
    "left CLAUDE.md untouched: it has uncommitted changes. Sync overwrites it only once git "
    "history holds what it would replace, so the next sync after a commit takes it over"
)


def never_asked(path: Path) -> str | None:
    raise AssertionError(f"git was asked about {path}")


def edited(_path: Path) -> str | None:
    return "it has uncommitted changes"


class TestClaudeMdTakeover:
    """CLAUDE.md is engine-owned, and an owner's uncommitted edit to it is never destroyed."""

    def test_a_missing_claude_md_is_written_without_asking_git(self, inst, template):
        # dex-new's order: its sync runs before `git init`, so there is no
        # repository to ask, and nothing on disk to lose.
        refresh = sync(inst.root, template=template, uncommitted=never_asked)
        assert (inst.root / "CLAUDE.md").read_text() == CLAUDE_MD
        assert "CLAUDE.md" in refresh.changed
        assert refresh.held is None

    def test_a_current_claude_md_is_neither_written_nor_asked_about(self, inst, template):
        (inst.root / "CLAUDE.md").write_text(CLAUDE_MD)
        refresh = sync(inst.root, template=template, uncommitted=never_asked)
        assert "CLAUDE.md" not in refresh.changed
        assert refresh.held is None

    def test_a_committed_claude_md_is_taken_over(self, inst, template):
        (inst.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        refresh = sync(inst.root, template=template, uncommitted=lambda _path: None)
        assert (inst.root / "CLAUDE.md").read_text() == CLAUDE_MD
        assert "CLAUDE.md" in refresh.changed
        assert refresh.held is None

    def test_an_uncommitted_edit_is_left_untouched_and_says_why(self, inst, template):
        (inst.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        asked: list[Path] = []

        def uncommitted(path: Path) -> str | None:
            asked.append(path)
            return edited(path)

        refresh = sync(inst.root, template=template, uncommitted=uncommitted)
        assert (inst.root / "CLAUDE.md").read_text() == OLD_CLAUDE_MD
        assert asked == [inst.root / "CLAUDE.md"]
        assert "CLAUDE.md" not in refresh.changed
        assert refresh.held == HELD_UNCOMMITTED

    def test_a_held_claude_md_holds_back_nothing_else(self, inst, template):
        (inst.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        refresh = sync(inst.root, template=template, uncommitted=edited)
        assert ".claude/dex-contract.md" in refresh.changed
        assert "bin/dex" in refresh.changed

    def test_the_report_says_so_and_counts_no_machinery_change(self, inst, template):
        (inst.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        channel, _ = make_channel("")
        report, _ = run(inst, channel, template, uncommitted=edited)
        assert HELD_UNCOMMITTED in report
        assert "refreshed: CLAUDE.md" not in report
        assert "**Machinery changes** — 6" in report

    def test_a_held_claude_md_alone_asks_for_no_commit(self, inst, template):
        sync(inst.root, template=template)
        (inst.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        channel, _ = make_channel("")
        report, _ = run(inst, channel, template, uncommitted=edited, migrate=lambda _root: [])
        assert HELD_UNCOMMITTED in report
        assert "**Machinery changes** — 0" in report
        assert "review + commit" not in report


RUN_ENDS = "**Instructions changed** — "


def last_line(report: str) -> str:
    return report.rstrip("\n").rsplit("\n", 1)[-1]


class TestInstructionsChanged:
    """A sync that replaces the instructions a run began with ends that run.

    A session loads CLAUDE.md, the contract and its skills before it syncs,
    so whatever sync rewrites or removes there leaves the run holding the
    previous text; bin/dex and .gitattributes are read by no session.
    """

    @pytest.fixture
    def current(self, inst, template):
        """An instance whose machinery already matches the template."""
        sync(inst.root, template=template)
        return inst

    @pytest.fixture
    def payloads(self, monkeypatch) -> list[Mapping[str, object]]:
        seen: list[Mapping[str, object]] = []
        real = surfaces.render

        def spy(surface: str, payload: Mapping[str, object]) -> str:
            seen.append(payload)
            return real(surface, payload)

        monkeypatch.setattr(surfaces, "render", spy)
        return seen

    def report(self, inst, template, **kwargs) -> str:
        kwargs.setdefault("uncommitted", lambda _path: None)
        channel, _ = make_channel("")
        report, _ = run(inst, channel, template, migrate=lambda _root: [], shipped=[], **kwargs)
        assert report is not None
        return report

    @pytest.mark.parametrize(
        "rel",
        [
            ".claude/skills/dex-run/SKILL.md",
            ".claude/skills/dex-run/references/ingest-item.md",
            ".claude/dex-contract.md",
            "CLAUDE.md",
        ],
    )
    def test_a_rewritten_instruction_file_ends_the_run(self, current, template, rel, payloads):
        (current.root / rel).write_text("the previous release's text\n")
        report = self.report(current, template)
        assert f"refreshed: {rel}" in report
        assert last_line(report).startswith(RUN_ENDS)
        assert report.count(RUN_ENDS) == 1
        assert payloads[-1]["instructions_changed"] is True

    def test_a_retired_skill_removed_ends_the_run(self, current, template):
        retired = current.root / ".claude" / "skills" / "dex-ingest"
        retired.mkdir()
        (retired / "SKILL.md").write_text("stale procedure\n")
        report = self.report(current, template)
        assert "removed .claude/skills/dex-ingest (retired engine skill)" in report
        assert last_line(report).startswith(RUN_ENDS)

    def test_a_retired_skill_file_removed_ends_the_run(self, current, template):
        references = current.root / ".claude" / "skills" / "dex-run" / "references"
        (references / "old-procedure.md").write_text("stale procedure\n")
        report = self.report(current, template)
        assert "(retired skill file)" in report
        assert last_line(report).startswith(RUN_ENDS)

    @pytest.mark.parametrize("rel", ["bin/dex", ".gitattributes"])
    def test_machinery_no_session_loads_never_ends_the_run(self, current, template, rel, payloads):
        (current.root / rel).write_text("the previous release's text\n")
        report = self.report(current, template)
        assert f"refreshed: {rel}" in report
        assert "Instructions changed" not in report
        assert "instructions_changed" not in payloads[-1]

    def test_nothing_changed_never_ends_the_run(self, current, template, payloads):
        report = self.report(current, template)
        assert "**Machinery changes** — 0" in report
        assert "Instructions changed" not in report
        assert "instructions_changed" not in payloads[-1]

    def test_a_held_claude_md_changes_no_instructions(self, current, template):
        (current.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        report = self.report(current, template, uncommitted=edited)
        assert HELD_UNCOMMITTED in report
        assert "Instructions changed" not in report

    def test_the_refresh_says_whether_the_instructions_changed(self, current, template):
        (current.root / ".claude" / "dex-contract.md").write_text("the previous release's\n")
        (current.root / "bin" / "dex").write_text("the previous release's\n")
        refresh = sync(current.root, template=template)
        assert refresh.instructions is True
        assert refresh.rewritten == (".claude/dex-contract.md",)
        (current.root / "bin" / "dex").write_text("the previous release's\n")
        refresh = sync(current.root, template=template)
        assert refresh == Refresh(changed=["bin/dex"])
        assert refresh.instructions is False


class TestClaudeMdAgainstGit:
    """The production seam: git's own status decides what sync may overwrite."""

    @pytest.fixture(autouse=True)
    def _a_git_of_its_own(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Keep the maintainer's git config, and any repository around the tmp tree, out."""
        if shutil.which("git") is None:
            pytest.skip("git is not on PATH")
        config = tmp_path / "gitconfig"
        config.write_text("")
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path))

    @staticmethod
    def git(root: Path, *args: str) -> None:
        subprocess.run(  # noqa: S603 — test-built args, no shell
            ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@t.test", *args],  # noqa: S607 — PATH resolution is the dependency contract
            check=True,
            capture_output=True,
        )

    def committed(self, root: Path) -> None:
        """A repository whose history holds the old, instance-written CLAUDE.md."""
        self.git(root, "init", "-q")
        (root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        self.git(root, "add", "CLAUDE.md")
        self.git(root, "commit", "-q", "-m", "the old CLAUDE.md")

    def test_an_edit_waits_for_its_commit_then_is_taken_over(self, inst, template):
        self.committed(inst.root)
        edit = OLD_CLAUDE_MD + "- grinding\n"
        (inst.root / "CLAUDE.md").write_text(edit)
        waiting = sync(inst.root, template=template)
        assert (inst.root / "CLAUDE.md").read_text() == edit
        assert waiting.held == HELD_UNCOMMITTED
        self.git(inst.root, "commit", "-q", "-am", "the owner's edit")
        taken = sync(inst.root, template=template)
        assert (inst.root / "CLAUDE.md").read_text() == CLAUDE_MD
        assert "CLAUDE.md" in taken.changed
        assert taken.held is None

    def test_a_staged_edit_waits(self, inst, template):
        self.committed(inst.root)
        (inst.root / "CLAUDE.md").write_text("staged\n")
        self.git(inst.root, "add", "CLAUDE.md")
        refresh = sync(inst.root, template=template)
        assert (inst.root / "CLAUDE.md").read_text() == "staged\n"
        assert refresh.held == HELD_UNCOMMITTED

    def test_a_claude_md_no_commit_holds_waits_whatever_the_config_hides(self, inst, template):
        self.git(inst.root, "init", "-q")
        self.git(inst.root, "config", "status.showUntrackedFiles", "no")
        (inst.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        refresh = sync(inst.root, template=template)
        assert (inst.root / "CLAUDE.md").read_text() == OLD_CLAUDE_MD
        assert refresh.held == HELD_UNCOMMITTED

    def test_an_ignored_claude_md_waits(self, inst, template):
        self.git(inst.root, "init", "-q")
        (inst.root / ".gitignore").write_text("CLAUDE.md\n")
        (inst.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        refresh = sync(inst.root, template=template)
        assert (inst.root / "CLAUDE.md").read_text() == OLD_CLAUDE_MD
        assert refresh.held == HELD_UNCOMMITTED

    def test_outside_a_repository_a_claude_md_that_differs_waits(self, inst, template):
        # No history holds it, so overwriting it would lose it for good.
        (inst.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        refresh = sync(inst.root, template=template)
        assert (inst.root / "CLAUDE.md").read_text() == OLD_CLAUDE_MD
        assert refresh.held is not None
        assert refresh.held.startswith(
            "left CLAUDE.md untouched: git cannot say whether it is committed "
            "(fatal: not a git repository"
        )

    def test_outside_a_repository_a_missing_claude_md_is_written(self, inst, template):
        refresh = sync(inst.root, template=template)
        assert (inst.root / "CLAUDE.md").read_text() == CLAUDE_MD
        assert refresh.held is None

    def test_with_no_git_at_all_a_claude_md_that_differs_waits(
        self, inst, template, tmp_path, monkeypatch
    ):
        (inst.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        nowhere = tmp_path / "no-git"
        nowhere.mkdir()
        monkeypatch.setenv("PATH", str(nowhere))
        refresh = sync(inst.root, template=template)
        assert (inst.root / "CLAUDE.md").read_text() == OLD_CLAUDE_MD
        assert refresh.held is not None
        assert refresh.held.startswith(
            "left CLAUDE.md untouched: git cannot say whether it is committed ([Errno 2]"
        )

    @staticmethod
    def refusing_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
        """The only git on PATH runs ``script`` and fails, the way a refusal does."""
        fake = tmp_path / "fake-bin"
        fake.mkdir()
        (fake / "git").write_text(f"#!/bin/sh\n{script}\n")
        (fake / "git").chmod(0o755)
        monkeypatch.setenv("PATH", str(fake))

    def test_a_refusal_is_named_by_its_first_line(self, inst, template, tmp_path, monkeypatch):
        # Dubious ownership is the real one: exit 128 and a paragraph of advice.
        self.refusing_git(tmp_path, monkeypatch, "printf 'fatal: one\\nhint: two\\n' >&2; exit 128")
        (inst.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        refresh = sync(inst.root, template=template)
        assert (inst.root / "CLAUDE.md").read_text() == OLD_CLAUDE_MD
        assert refresh.held is not None
        assert refresh.held.startswith(
            "left CLAUDE.md untouched: git cannot say whether it is committed (fatal: one)."
        )

    def test_a_refusal_in_bytes_that_are_not_utf8_still_leaves_it_alone(
        self, inst, template, tmp_path, monkeypatch
    ):
        self.refusing_git(tmp_path, monkeypatch, r"printf '\377 fatal: bytes\n' >&2; exit 128")
        (inst.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        refresh = sync(inst.root, template=template)
        assert (inst.root / "CLAUDE.md").read_text() == OLD_CLAUDE_MD
        assert refresh.held is not None
        assert "(\N{REPLACEMENT CHARACTER} fatal: bytes)." in refresh.held

    def test_a_silent_refusal_is_named_by_its_exit_code(
        self, inst, template, tmp_path, monkeypatch
    ):
        self.refusing_git(tmp_path, monkeypatch, "exit 3")
        (inst.root / "CLAUDE.md").write_text(OLD_CLAUDE_MD)
        refresh = sync(inst.root, template=template)
        assert (inst.root / "CLAUDE.md").read_text() == OLD_CLAUDE_MD
        assert refresh.held is not None
        assert refresh.held.startswith(
            "left CLAUDE.md untouched: git cannot say whether it is committed (exit 3)."
        )


class TestChatConnection:
    """Sync notices the gap between this instance and each chat client here."""

    @pytest.fixture(autouse=True)
    def _only_the_clients_a_test_asks_for(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Put both clients inside the tmp tree, and neither on the machine.

        Without this, a developer who has Claude Code installed gets a second
        client in every assertion here and their own live config read.
        """
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        empty = tmp_path / "empty-bin"
        empty.mkdir()
        monkeypatch.setenv("PATH", str(empty))

    @staticmethod
    def code_cli(tmp_path: Path) -> None:
        """A `claude` on PATH, so the code client counts as installed here."""
        binary = tmp_path / "empty-bin" / "claude"
        binary.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        binary.chmod(0o755)

    @staticmethod
    def desktop_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, servers: dict) -> Path:
        """A desktop app config where a mac's own would be (HOME is pinned)."""
        monkeypatch.setattr(sys, "platform", "darwin")
        config = tmp_path / "Library/Application Support/Claude/claude_desktop_config.json"
        config.parent.mkdir(parents=True)
        config.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
        return config

    def test_no_client_at_all_is_no_line_at_all(self, inst, template):
        # Sync runs on Linux boxes and cloud runners; there is nothing to
        # offer where no client can be.
        channel, _ = make_channel("")
        report, _ = run(inst, channel, template)
        assert "Chat connection" not in report

    def test_an_app_with_no_dex_reaches_the_owner_through_the_report(
        self, inst, template, tmp_path, monkeypatch
    ):
        self.desktop_config(tmp_path, monkeypatch, {})
        channel, _ = make_channel("")
        report, _ = run(inst, channel, template)
        assert "the Claude desktop app's chat: no dex is connected" in report
        assert "docs/connect.md" in report

    def test_an_instance_outside_the_roster_is_named_as_such(
        self, inst, template, tmp_path, monkeypatch
    ):
        self.desktop_config(
            tmp_path,
            monkeypatch,
            {"dex": {"args": ["serve", "--instance", str(tmp_path / "somewhere-else")]}},
        )
        channel, _ = make_channel("")
        report, _ = run(inst, channel, template)
        assert "the connected dex serves other instances but not this one" in report

    def test_claude_code_is_its_own_offer(self, inst, template, tmp_path, monkeypatch):
        # The state this check was rewritten for: wired into one client and
        # not the other, which one bit for two clients reported as connected.
        self.code_cli(tmp_path)
        self.desktop_config(
            tmp_path,
            monkeypatch,
            {
                "dex": {
                    "command": str(inst.root / "bin" / "dex"),
                    "args": ["serve", "--instance", str(inst.root.resolve())],
                }
            },
        )
        (inst.root / "bin").mkdir(parents=True, exist_ok=True)
        (inst.root / "bin" / "dex").write_text("#!/bin/sh\n", encoding="utf-8")
        channel, _ = make_channel("")
        report, _ = run(inst, channel, template)
        assert "the Claude desktop app's chat" not in report
        assert "Claude Code sessions on this machine: no dex is connected" in report

    def test_a_connected_instance_is_never_nagged(self, inst, template, tmp_path, monkeypatch):
        self.desktop_config(
            tmp_path,
            monkeypatch,
            {
                "dex": {
                    "command": str(inst.root / "bin" / "dex"),
                    "args": ["serve", "--instance", str(inst.root.resolve())],
                }
            },
        )
        (inst.root / "bin").mkdir(parents=True, exist_ok=True)
        (inst.root / "bin" / "dex").write_text("#!/bin/sh\n", encoding="utf-8")
        channel, _ = make_channel("")
        report, _ = run(inst, channel, template)
        assert "Chat connection" not in report


def no_migrations(_root: Path) -> list[AppliedMigration]:
    return []


class Outcome:
    """A switch that does nothing but report ``outcome``, and keeps what sync handed it."""

    def __init__(self, outcome: Switch | None) -> None:
        self.outcome = outcome
        self.handed: list[tuple[Path, str, datetime.datetime]] = []

    def __call__(
        self, root: Path, *, engine_version: str, now: Callable[[], datetime.datetime]
    ) -> Switch | None:
        self.handed.append((root, engine_version, now()))
        return self.outcome


class TestSharedServerSwitch:
    """Sync moves a connected Mac onto the shared server, and says what that did."""

    @staticmethod
    def sync_with(inst, template, outcome: Switch | None, gh: FakeGh | None = None) -> str:
        channel, _ = make_channel("")
        report, _ = run(
            inst,
            channel,
            template,
            migrate=no_migrations,
            switch=Outcome(outcome),
            gh=gh or FakeGh(),
        )
        assert report is not None
        return report

    @pytest.mark.parametrize(
        ("outcome", "line"),
        [
            pytest.param(
                Switch(SwitchResult.SWITCHED),
                "**Shared server** — Claude Code now uses the shared dex server",
                id="switched",
            ),
            pytest.param(
                Switch(SwitchResult.RELOADED),
                "**Shared server** — the shared dex server's launchd job was not loaded",
                id="reloaded",
            ),
            pytest.param(
                Switch(SwitchResult.FAILED, SwitchFailure.NO_ANSWER),
                "**Shared server** — the move to the shared dex server failed (`no-answer`)",
                id="failed",
            ),
        ],
    )
    def test_what_the_switch_did_is_on_the_report(self, inst, template, outcome, line):
        assert line in self.sync_with(inst, template, outcome)

    def test_the_switch_runs_as_the_running_engine_by_sync_s_clock(self, inst, template):
        # A failed move is remembered against the release and the time.
        switch = Outcome(None)
        channel, _ = make_channel("")
        run(inst, channel, template, migrate=no_migrations, switch=switch, gh=FakeGh())
        assert switch.handed == [(inst.root, RUNNING, NOW)]

    def test_nothing_done_is_no_line_and_nothing_filed(self, inst, template):
        gh = FakeGh()
        report = self.sync_with(inst, template, None, gh)
        assert "Shared server" not in report
        assert gh.calls == []

    def test_a_success_files_nothing(self, inst, template):
        gh = FakeGh()
        self.sync_with(inst, template, Switch(SwitchResult.SWITCHED), gh)
        assert gh.calls == []

    def test_a_failure_is_filed_as_an_engine_issue(self, inst, template):
        gh = FakeGh()
        report = self.sync_with(
            inst, template, Switch(SwitchResult.FAILED, SwitchFailure.NO_ANSWER), gh
        )
        failure = switch_issue(SwitchFailure.NO_ANSWER, error=None, engine_version=RUNNING)
        (create,) = gh.of("create")
        assert create[create.index("--title") + 1] == failure.title
        assert create[create.index("--body") + 1] == failure.body(None)
        assert "filed engine issue #7: the shared dex server switch failed (no-answer)" in report
        (record,) = [
            json.loads(line)
            for line in (inst.root / "state" / "issue-reports.jsonl").read_text().splitlines()
        ]
        assert record["fingerprint"] == failure.fingerprint
        assert record["date"] == TODAY.isoformat()

    def test_a_second_identical_failure_files_nothing_more(self, inst, template):
        gh = FakeGh()
        failed = Switch(SwitchResult.FAILED, SwitchFailure.NO_ANSWER)
        self.sync_with(inst, template, failed, gh)
        self.sync_with(inst, template, failed, gh)
        assert len(gh.of("create")) == 1

    def test_the_owner_s_report_issues_gate_holds(self, inst, template):
        (inst.root / "state").mkdir()
        (inst.root / "state" / "config.json").write_text('{"report_issues": false}')
        gh = FakeGh()
        report = self.sync_with(
            inst, template, Switch(SwitchResult.FAILED, SwitchFailure.JOB_MISSING), gh
        )
        assert gh.calls == []
        assert "nothing filed upstream" in report

    def test_a_config_that_will_not_read_files_nothing_and_the_sync_completes(self, inst, template):
        (inst.root / "state").mkdir()
        (inst.root / "state" / "config.json").write_text("{")
        gh = FakeGh()
        report = self.sync_with(
            inst, template, Switch(SwitchResult.FAILED, SwitchFailure.NO_ANSWER), gh
        )
        assert gh.calls == []
        assert "the shared dex server switch's failure was not filed" in report

    def test_the_connection_line_reads_what_the_switch_left(
        self, inst, template, tmp_path, monkeypatch
    ):
        # Claude Code is here and holds no dex, until the switch files the
        # shared server's entry and its job: the report reads the after.
        empty = tmp_path / "empty-bin"
        empty.mkdir()
        (empty / "claude").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (empty / "claude").chmod(0o755)
        monkeypatch.setenv("PATH", str(empty))
        monkeypatch.setattr(sys, "platform", "darwin")

        def switched(
            root: Path, *, engine_version: str, now: Callable[[], datetime.datetime]
        ) -> Switch:
            assert (engine_version, now()) == (RUNNING, NOW)
            (tmp_path / ".claude.json").write_text(
                json.dumps({"mcpServers": {"dex": {"type": "http", "url": launchd.url()}}})
            )
            plist = launchd.plist_path()
            plist.parent.mkdir(parents=True)
            plist.write_bytes(launchd.render(root, [root], path="/usr/bin"))
            return Switch(SwitchResult.SWITCHED)

        channel, _ = make_channel("")
        report, _ = run(
            inst, channel, template, migrate=no_migrations, switch=switched, gh=FakeGh()
        )
        assert report is not None
        assert "Claude Code now uses the shared dex server" in report
        assert "Chat connection" not in report

    def test_a_switch_that_crashes_still_completes_the_sync(
        self, inst, template, tmp_path, monkeypatch
    ):
        # The real switch, on a connected Mac, with launchd raising what no
        # step expects: the sync reports it, files it, and finishes.
        connected(inst, tmp_path, monkeypatch)
        gh = FakeGh()
        switch = functools.partial(
            switch_code,
            platform="darwin",
            claude=refuse_all,
            launchctl=explode,
            answer=refuse_all,
            home=tmp_path / "job-home",
            label="com.example.dex-test",
            port=47999,
            lock=tmp_path / "switch.lock",
        )
        channel, _ = make_channel("")
        report, _ = run(inst, channel, template, migrate=no_migrations, switch=switch, gh=gh)
        assert report is not None
        assert "stopped on an unexpected error (`crashed`, RuntimeError)" in report
        (create,) = gh.of("create")
        body = create[create.index("--body") + 1]
        assert body.splitlines()[-3:] == [
            f"- engine: {RUNNING}",
            "- reason: crashed",
            "- error: RuntimeError",
        ]
        # Nothing from the machine: not the instance, not the home, not
        # what the exception said.
        for arg in create:
            assert str(tmp_path) not in arg
            assert "launchd fell over" not in arg


def connected(inst: Instance, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``inst`` the anchor Claude Code runs, on this release, on a Mac with Claude Code."""
    (inst.root / "corpus").mkdir()
    (inst.root / "state").mkdir()
    write_pin(inst.root, f"v{RUNNING}", commit_for(f"v{RUNNING}"))
    shim = inst.root / "bin" / "dex"
    shim.parent.mkdir()
    shim.write_text("#!/bin/sh\n")
    entry = {
        "type": "stdio",
        "command": str(shim),
        "args": ["serve", "--instance", str(inst.root)],
        "env": {},
    }
    (tmp_path / ".claude.json").write_text(json.dumps({"mcpServers": {"dex": entry}}))
    bin_dir = tmp_path / "path-bin"
    bin_dir.mkdir()
    (bin_dir / "claude").write_text("#!/bin/sh\nexit 0\n")
    (bin_dir / "claude").chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))


def explode(_args: object) -> NoReturn:
    raise RuntimeError("launchd fell over")


def refuse_all(*_args: object, **_kwargs: object) -> NoReturn:
    raise AssertionError("the switch went past launchd")


class TestMain:
    def test_main_renders_the_report_from_cwd(self, inst, template, monkeypatch, capsys):
        channel, _ = make_channel("")
        monkeypatch.setattr("dex_engine.sync.default_channel", lambda: channel)
        monkeypatch.setattr("dex_engine.sync.bundled_template", lambda: template)
        monkeypatch.chdir(inst.root)
        main([])
        out = capsys.readouterr().out
        assert "## Sync — engine unpinned" in out
        assert "### Migrations applied — 21" in out

    def test_main_is_loud_on_a_garbage_pin(self, inst, template, monkeypatch):
        (inst.root / PIN_FILE).write_text("garbage\n")
        channel, _ = make_channel(listing_for("v0.1.0"))
        monkeypatch.setattr("dex_engine.sync.default_channel", lambda: channel)
        monkeypatch.setattr("dex_engine.sync.bundled_template", lambda: template)
        monkeypatch.chdir(inst.root)
        with pytest.raises(SystemExit, match=r"dex-sync: .*not a release tag"):
            main([])
