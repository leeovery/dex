"""Tests for inbox.py: the device-tested materialization sequence, hermetic."""

import dataclasses
import hashlib
import os
import subprocess
import urllib.error

import pytest

from dex_engine.inbox import (
    GithubSeams,
    InboxFailure,
    InboxResult,
    _api_request,
    _download_asset,
    _rewrite_pointer,
    _run_git,
    build_parser,
    ensure,
    main,
    parse_capture,
    reconcile,
)
from dex_engine.pipeline.types import Instance
from tests.capabilities.conftest import fixture_bytes
from tests.drivers.conftest import truncating_server

REPO = "owner/instance"
ASSET_URL = "https://api.github.com/repos/owner/instance/releases/assets/123"
OTHER_ASSET_URL = "https://api.github.com/repos/owner/instance/releases/assets/456"
NAME = "20260818-101530.jpg"
DATA = b"\xff\xd8\xff\xe0 jpeg bytes"
REL = f"media/{hashlib.sha1(b'asset/123').hexdigest()[:6]}/{NAME}"  # noqa: S324 — content key, mirrors inbox

RELEASE_URL = f"/repos/{REPO}/releases/tags/inbox"


class FakeGithub:
    """Scriptable API + download + git seams, with call recording."""

    def __init__(self, *, asset_status=200, release_status=200, assets=None, lfs_ok=True):
        self.asset_status = asset_status
        self.release_status = release_status
        self.assets = assets or []
        self.lfs_ok = lfs_ok
        self.deleted: list[str] = []
        self.api_calls: list[tuple[str, str]] = []
        self.posted: list[dict[str, object]] = []
        self.git_calls: list[list[str]] = []
        # Every seam call in one interleaved log, so ordering across seams
        # (git-add BEFORE asset delete) is assertable.
        self.ops: list[tuple] = []
        self.lines: list[str] = []
        self.downloads = 0
        self.blobs = {ASSET_URL: DATA}

    # -- seams ------------------------------------------------------------

    def api(self, url, token, method="GET", data=None):
        assert token, "api must never be called without auth"
        self.api_calls.append((method, url))
        self.ops.append(("api", method, url))
        if method == "DELETE":
            self.deleted.append(url)
            asset_id = int(url.rsplit("/", 1)[-1])
            self.assets = [a for a in self.assets if a.get("id") != asset_id]
            return 204, None
        if url in self.blobs:
            if self.asset_status != 200:
                return self.asset_status, None
            return 200, {"name": NAME, "size": len(self.blobs[url])}
        if url == RELEASE_URL:
            if self.release_status != 200:
                return self.release_status, None
            return 200, {"id": 9, "assets": self.assets}
        if url == f"/repos/{REPO}/releases" and method == "POST":
            self.posted.append(data or {})
            return 201, {"id": 9}
        raise AssertionError(f"unexpected api call {method} {url}")

    def download(self, url, token):
        assert token
        self.downloads += 1
        return self.blobs[url]

    def git(self, args):
        self.git_calls.append(list(args))
        self.ops.append(("git", *args))
        if args == ["config", "--get", "remote.origin.url"]:
            return 0, f"git@github.com:{REPO}.git\n"
        if args[0] == "check-attr":
            return 0, f"{args[-1]}: filter: {'lfs' if self.lfs_ok else 'unspecified'}\n"
        if args[0] in {"add", "reset", "checkout"}:
            return 0, ""
        if args[0] == "cat-file":
            return (0, "version https://git-lfs.github.com/spec/v1\noid sha256:...\n")
        raise AssertionError(f"unexpected git call {args}")

    def seams(self, token="tok") -> GithubSeams:  # noqa: S107 — a fake token, not a credential
        return GithubSeams(
            api=self.api,
            download=self.download,
            git=self.git,
            token=lambda: token,
            echo=self.lines.append,
        )

    @property
    def out(self) -> str:
        return "\n".join(self.lines)


def write_capture(instance, name="20260818-101530.md", *, asset=ASSET_URL, note="the note"):
    fm = f"---\nasset: {asset}\nname: {NAME}\n---\n\n" if asset else ""
    path = instance.root / "inbox" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(fm + note + "\n")
    return path


class TestParseCapture:
    def test_plain_body(self):
        fm, body = parse_capture("https://example.test/a\n\nwhy I saved it\n")
        assert fm == {}
        assert "why I saved it" in body

    def test_frontmatter_and_body(self):
        fm, body = parse_capture(f"---\nasset: {ASSET_URL}\nname: {NAME}\n---\n\nnote\n")
        assert fm == {"asset": ASSET_URL, "name": NAME}
        assert body == "note\n"

    def test_bom_and_crlf_tolerated(self):
        fm, body = parse_capture(f"﻿---\r\nasset: {ASSET_URL}\r\n---\r\nnote\r\n")
        assert fm == {"asset": ASSET_URL}
        assert body == "note\n"

    def test_unterminated_frontmatter_is_all_body(self):
        fm, body = parse_capture("---\nasset: x\nno closing fence\n")
        assert fm == {}
        assert body.startswith("---")


class TestMaterialize:
    def test_full_sequence_in_order(self, instance):
        capture = write_capture(instance)
        gh = FakeGithub()
        result = reconcile(instance, gh.seams())
        assert result.exit_code == 0
        # The binary landed at the derived path.
        assert (instance.root / REL).read_bytes() == DATA
        # LFS verification ran BEFORE the delete (order is load-bearing: a
        # file that failed to stage must keep its only remote copy).
        add_at = gh.ops.index(("git", "add", "--", REL))
        delete_at = gh.ops.index(("api", "DELETE", ASSET_URL))
        assert add_at < delete_at
        assert gh.deleted == [ASSET_URL]
        # The pointer was rewritten to media:.
        fm, body = parse_capture(capture.read_text())
        assert fm == {"media": REL}
        assert body == "the note\n"
        assert f"ok {capture.name} -> {REL}" in gh.out
        assert "1/1 staged asset(s) materialized" in gh.out
        assert "commit and push" in gh.out
        assert "only copy" in gh.out

    def test_document_capture_notes_extraction_routing(self, instance):
        gh = FakeGithub()
        gh.blobs[ASSET_URL] = fixture_bytes("report.docx")
        write_capture(instance)
        reconcile(instance, gh.seams())
        assert "document — queues for extraction" in gh.out

    def test_image_capture_has_no_extraction_note(self, instance):
        gh = FakeGithub()
        write_capture(instance)
        reconcile(instance, gh.seams())
        assert "queues for extraction" not in gh.out

    def test_malformed_asset_url_fails_loud(self, instance):
        write_capture(instance, asset="https://evil.example/assets/1")
        gh = FakeGithub()
        assert reconcile(instance, gh.seams()).exit_code == 1
        assert "malformed asset URL" in gh.out
        assert "may be lost" in gh.out

    @pytest.mark.parametrize(
        ("capture", "github", "why"),
        [
            ({"asset": "https://evil.example/assets/1"}, {}, "lost"),
            ({}, {"asset_status": 404}, "missing"),
            ({}, {"asset_status": 404, "release_status": 404}, None),
            ({}, {"asset_status": 404, "release_status": 500}, None),
            ({}, {"asset_status": 500}, None),
            ({}, {"lfs_ok": False}, None),
        ],
        ids=["malformed", "gone", "repo unseen", "release unread", "no answer", "not a pointer"],
    )
    def test_a_file_is_missing_only_from_a_release_the_token_can_read(
        self, instance, capture, github, why
    ):
        write_capture(instance, **capture)
        gh = FakeGithub(**github)
        gh.assets = []
        [failure] = [one for one in reconcile(instance, gh.seams()).failures if one.capture]
        assert (failure.lost, failure.missing) == (why == "lost", why == "missing")

    def test_a_file_its_release_still_lists_is_not_missing(self, instance):
        write_capture(instance)
        gh = FakeGithub(asset_status=404)
        gh.assets = [{"id": 123, "name": NAME}]
        [failure] = reconcile(instance, gh.seams()).failures
        assert not failure.missing

    def test_a_nameless_pointer_to_a_file_that_is_gone_is_missing_too(self, instance):
        capture = write_capture(instance)
        capture.write_text(f"---\nasset: {ASSET_URL}\n---\n\nnote\n")
        gh = FakeGithub(asset_status=404)
        gh.assets = []
        [failure] = reconcile(instance, gh.seams()).failures
        assert (failure.lost, failure.missing) == (False, True)

    def test_gone_asset_with_local_file_updates_pointer(self, instance):
        capture = write_capture(instance)
        dest = instance.root / REL
        dest.parent.mkdir(parents=True)
        dest.write_bytes(DATA)
        gh = FakeGithub(asset_status=404)
        assert reconcile(instance, gh.seams()).exit_code == 0
        assert "asset already ingested; pointer updated" in gh.out
        assert parse_capture(capture.read_text())[0] == {"media": REL}

    def test_gone_asset_without_local_file_says_pull_first(self, instance):
        write_capture(instance)
        gh = FakeGithub(asset_status=404)
        assert reconcile(instance, gh.seams()).exit_code == 1
        assert "git pull first" in gh.out

    def test_lookup_failure_fails_that_capture(self, instance):
        write_capture(instance)
        gh = FakeGithub(asset_status=500)
        assert reconcile(instance, gh.seams()).exit_code == 1
        assert "asset lookup returned 500" in gh.out

    def test_size_mismatch_fails_and_deletes_nothing(self, instance):
        write_capture(instance)
        gh = FakeGithub()

        def short_download(url, token):  # noqa: ARG001 — scripted result
            return DATA[:3]

        seams = GithubSeams(
            api=gh.api,
            download=short_download,
            git=gh.git,
            token=lambda: "tok",
            echo=gh.lines.append,
        )
        assert reconcile(instance, seams).exit_code == 1
        assert "expected" in gh.out
        assert gh.deleted == []

    def test_lfs_failure_keeps_the_asset(self, instance):
        write_capture(instance)
        gh = FakeGithub(lfs_ok=False)
        assert reconcile(instance, gh.seams()).exit_code == 1
        assert "did not stage as an LFS pointer" in gh.out
        assert "Asset NOT deleted" in gh.out
        assert gh.deleted == []

    def test_existing_file_of_right_size_skips_the_download(self, instance):
        write_capture(instance)
        dest = instance.root / REL
        dest.parent.mkdir(parents=True)
        dest.write_bytes(DATA)
        gh = FakeGithub()
        assert reconcile(instance, gh.seams()).exit_code == 0
        assert gh.downloads == 0

    def test_an_existing_file_of_another_size_is_fetched_again(self, instance):
        # A clone without the LFS smudge holds the pointer text where the
        # bytes belong: the asset is still staged, so its bytes come back.
        write_capture(instance)
        dest = instance.root / REL
        dest.parent.mkdir(parents=True)
        dest.write_text(f"version https://git-lfs.github.com/spec/v1\nsize {len(DATA)}\n")
        gh = FakeGithub()
        assert reconcile(instance, gh.seams()).exit_code == 0
        assert gh.downloads == 1
        assert dest.read_bytes() == DATA

    def test_one_bad_capture_never_aborts_the_loop(self, instance):
        write_capture(instance, "20260818-000001.md", asset="https://evil.example/a/1")
        write_capture(instance, "20260818-000002.md")
        gh = FakeGithub()
        assert reconcile(instance, gh.seams()).exit_code == 1
        assert "1/2 staged asset(s) materialized" in gh.out

    def test_one_unreadable_capture_never_aborts_the_reconcile(self, instance):
        # Raw bytes saved as .md (a botched phone capture): that file FAILs
        # alone; the staged capture beside it still materializes.
        binary = instance.root / "inbox" / "20260818-000000.md"
        binary.parent.mkdir(exist_ok=True)
        binary.write_bytes(b"\xff\xfe\x00 raw bytes, not utf-8")
        write_capture(instance, "20260818-000002.md")
        gh = FakeGithub()
        assert reconcile(instance, gh.seams()).exit_code == 1
        assert "FAIL 20260818-000000.md: unreadable capture" in gh.out
        assert "1/1 staged asset(s) materialized" in gh.out
        assert "0 text capture(s) untouched" in gh.out

    def test_binary_staged_blob_fails_the_pointer_check_not_the_run(self, instance):
        # The seam hands back a tolerantly-decoded raw blob (gitattributes
        # present but `git lfs install` never ran): the intended diagnostic
        # fires and the remote copy survives.
        write_capture(instance)
        gh = FakeGithub()

        def raw_blob_git(args):
            if args[0] == "cat-file":
                return 0, b"\xff\xd8\xff\xe0 jpeg bytes".decode("utf-8", "replace")
            return gh.git(args)

        seams = GithubSeams(
            api=gh.api,
            download=gh.download,
            git=raw_blob_git,
            token=lambda: "tok",
            echo=gh.lines.append,
        )
        assert reconcile(instance, seams).exit_code == 1
        assert "did not stage as an LFS pointer" in gh.out
        assert gh.deleted == []


class TestMediaDirectory:
    """A staged file is filed under its asset, never under its file name."""

    @pytest.mark.parametrize(
        "second",
        [b"\xff\xd8\xff\xe0 JPEG BYTES", DATA + b" and then some"],
        ids=["same size", "other size"],
    )
    def test_one_file_name_staged_twice_keeps_both_files(self, instance, second):
        first = write_capture(instance, "20260818-101530.md")
        other = write_capture(instance, "20260818-101531.md", asset=OTHER_ASSET_URL)
        gh = FakeGithub()
        gh.blobs[OTHER_ASSET_URL] = second
        assert reconcile(instance, gh.seams()).exit_code == 0
        pointers = [parse_capture(capture.read_text())[0]["media"] for capture in (first, other)]
        assert pointers[0] != pointers[1]
        assert [(instance.root / pointer).read_bytes() for pointer in pointers] == [DATA, second]
        assert gh.downloads == 2
        assert sorted(gh.deleted) == [ASSET_URL, OTHER_ASSET_URL]

    def test_media_filed_by_its_name_before_is_never_touched(self, instance):
        # No migration moves media filed under the old name key: a capture
        # staging that same name now lands beside it, and leaves it be.
        earlier = instance.root / "media" / hashlib.sha1(f"media/{NAME}".encode()).hexdigest()[:6]  # noqa: S324 — the key before assets
        earlier.mkdir(parents=True)
        (earlier / NAME).write_bytes(b"an earlier capture")
        capture = write_capture(instance)
        gh = FakeGithub()
        assert reconcile(instance, gh.seams()).exit_code == 0
        assert (earlier / NAME).read_bytes() == b"an earlier capture"
        assert parse_capture(capture.read_text())[0] == {"media": REL}
        assert (instance.root / REL).read_bytes() == DATA


class TestReconcileModes:
    def test_no_inbox_dir_is_a_notice(self, instance):
        gh = FakeGithub()
        assert reconcile(instance, gh.seams()).exit_code == 0
        assert "no inbox/ here" in gh.out

    def test_text_captures_pass_through_untouched(self, instance):
        capture = write_capture(instance, asset=None, note="https://example.test/a\n\nnote")
        before = capture.read_text()
        gh = FakeGithub()
        assert reconcile(instance, gh.seams()).exit_code == 0
        assert capture.read_text() == before
        assert "1 capture(s), none with staged assets" in gh.out
        assert "commit and push" not in gh.out

    def test_staged_without_auth_exits_loud(self, instance):
        write_capture(instance)
        gh = FakeGithub()
        assert reconcile(instance, gh.seams(token=None)).exit_code == 1
        assert "staged assets need GitHub auth" in gh.out

    def test_no_auth_notes_skipped_checks(self, instance):
        write_capture(instance, asset=None)
        gh = FakeGithub()
        assert reconcile(instance, gh.seams(token=None)).exit_code == 0
        assert "no GitHub auth here" in gh.out
        assert "skipped, not passed" in gh.out

    def test_missing_origin_remote_is_named_not_blamed_on_auth(self, instance):
        # Auth is fine; the repo has no origin remote — the note must send
        # the owner to `git remote add origin`, not `gh auth login`.
        write_capture(instance, asset=None)
        gh = FakeGithub()

        def no_remote(args):
            if args == ["config", "--get", "remote.origin.url"]:
                return 1, ""
            return gh.git(args)

        seams = GithubSeams(
            api=gh.api,
            download=gh.download,
            git=no_remote,
            token=lambda: "tok",
            echo=gh.lines.append,
        )
        assert reconcile(instance, seams).exit_code == 0
        assert "no origin remote" in gh.out
        assert "no GitHub auth" not in gh.out
        assert "skipped, not passed" in gh.out

    def test_missing_release_self_heals(self, instance):
        write_capture(instance, asset=None)
        gh = FakeGithub(release_status=404)
        assert reconcile(instance, gh.seams()).exit_code == 0
        assert "created inbox release" in gh.out
        # The tag is where every capture client uploads, and a prerelease is
        # never shown as the repository's latest release.
        assert [(made["tag_name"], made["prerelease"]) for made in gh.posted] == [("inbox", True)]

    def test_orphaned_assets_reported(self, instance):
        write_capture(instance)  # references asset 123
        gh = FakeGithub(
            assets=[
                {"id": 123, "name": NAME, "size": 3, "url": ASSET_URL},
                {
                    "id": 999,
                    "name": "stray.png",
                    "size": 7,
                    "url": "https://api.github.com/repos/owner/instance/releases/assets/999",
                },
            ]
        )
        reconcile(instance, gh.seams())
        assert "1 asset(s) on the inbox release have no capture pointer" in gh.out
        assert "stray.png" in gh.out

    def test_a_file_whose_capture_still_waits_for_it_is_not_stray(self, instance):
        # The first capture is one no reader can open, so the pointer that
        # counts is read past it.
        unreadable = instance.root / "inbox" / "1.md"
        unreadable.parent.mkdir(exist_ok=True)
        unreadable.write_bytes(b"\xff\xfe")
        write_capture(instance)
        waiting = {"id": 123, "name": NAME, "size": 3, "url": ASSET_URL}
        gh = FakeGithub(assets=[waiting, STRAY], lfs_ok=False)
        reconcile(instance, gh.seams())
        assert gh.deleted == []
        assert "1 asset(s) on the inbox release have no capture pointer" in gh.out
        assert f"{NAME} (3 bytes)" not in gh.out


STRAY = {
    "id": 999,
    "name": "stray.png",
    "size": 7,
    "url": "https://api.github.com/repos/owner/instance/releases/assets/999",
}


class TestResult:
    """What a reconcile found, as the caller driving it in process reads it."""

    def test_a_clean_reconcile_counts_what_it_moved_and_what_is_there(self, instance):
        write_capture(instance)
        write_capture(instance, "20260818-101531.md", asset=None)
        result = reconcile(instance, FakeGithub().seams())
        assert result == InboxResult(
            materialized=1, captures=2, written=(REL, "inbox/20260818-101530.md")
        )

    def test_every_file_brought_in_is_counted(self, instance):
        write_capture(instance)
        write_capture(instance, "20260818-101531.md")
        assert reconcile(instance, FakeGithub().seams()).materialized == 2

    def test_no_inbox_is_an_empty_result(self, tmp_path):
        assert reconcile(Instance(root=tmp_path), FakeGithub().seams()) == InboxResult()

    def test_each_failed_capture_is_named_with_the_reason_its_line_gives(self, instance):
        unreadable = instance.root / "inbox" / "1.md"
        unreadable.parent.mkdir(exist_ok=True)
        unreadable.write_bytes(b"\xff\xfe")
        write_capture(instance, "2.md", asset="https://evil.example/a/1")
        write_capture(instance, "3.md")
        write_capture(instance, "4.md", asset=OTHER_ASSET_URL)
        gh = FakeGithub()
        gh.blobs[OTHER_ASSET_URL] = DATA

        def drop_one(url, token):
            if url == OTHER_ASSET_URL:
                raise OSError("connection reset")
            return gh.download(url, token)

        result = reconcile(instance, dataclasses.replace(gh.seams(), download=drop_one))
        assert (result.materialized, result.captures, result.exit_code) == (1, 4, 1)
        assert [failure.capture for failure in result.failures] == ["1.md", "2.md", "4.md"]
        assert result.failures[-1].why == "connection reset"
        assert [f"  FAIL {failure.capture}: {failure.why}" for failure in result.failures] == [
            line for line in gh.lines if "FAIL" in line
        ]

    def test_staged_captures_without_auth_fail_as_a_whole(self, instance):
        write_capture(instance)
        gh = FakeGithub()
        result = reconcile(instance, gh.seams(token=None))
        assert result == InboxResult(
            captures=1, failures=(InboxFailure(capture=None, why=gh.lines[-1]),), exit_code=1
        )

    def test_a_release_that_will_not_answer_is_a_failure_of_no_capture(self, instance):
        write_capture(instance, asset=None)
        gh = FakeGithub(release_status=500)
        result = reconcile(instance, gh.seams())
        why = f"release lookup on {REPO} returned 500"
        assert result == InboxResult(
            captures=1, failures=(InboxFailure(capture=None, why=why),), exit_code=1
        )
        assert gh.lines[-1] == f"FAIL: {why}"

    def test_stray_assets_are_one_note_and_no_failure(self, instance):
        write_capture(instance, asset=None)
        gh = FakeGithub(assets=[STRAY])
        result = reconcile(instance, gh.seams())
        [note] = result.notes
        assert result.exit_code == 0
        assert note.startswith("1 asset(s) on the inbox release have no capture pointer")
        assert note.endswith(f": stray.png (7 bytes) — {STRAY['url']}")
        assert gh.lines[-1] == f"  stray.png (7 bytes) — {STRAY['url']}"

    def test_skipped_release_checks_are_a_note_and_no_failure(self, instance):
        write_capture(instance, asset=None)
        gh = FakeGithub()
        result = reconcile(instance, gh.seams(token=None))
        assert result.exit_code == 0
        assert [f"note: {note}" for note in result.notes] == [gh.lines[-1]]

    def test_an_asset_that_would_not_delete_is_a_note_and_still_materialized(self, instance):
        write_capture(instance)
        gh = FakeGithub()

        def undeletable(url, token, method="GET", data=None):
            return (500, None) if method == "DELETE" else gh.api(url, token, method, data)

        result = reconcile(instance, dataclasses.replace(gh.seams(), api=undeletable))
        [note] = result.notes
        assert (result.materialized, result.failures, result.exit_code) == (1, (), 0)
        assert f"  warn {note}" in gh.lines


class TestWritten:
    """The paths to commit, which hold wherever the reconcile failed."""

    CAPTURE = "inbox/20260818-101530.md"

    def test_a_pointer_that_will_not_rewrite_still_leaves_its_media_file(
        self, instance, monkeypatch
    ):
        write_capture(instance)
        gh = FakeGithub()

        def full(_path, _text):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr("dex_engine.atomic.write_text", full)
        result = reconcile(instance, gh.seams())
        assert gh.deleted == [ASSET_URL]
        assert (result.materialized, result.exit_code) == (0, 1)
        assert result.written == (REL,)

    def test_the_next_run_names_that_file_again_with_its_capture(self, instance):
        # The asset is gone and the file may never have been committed.
        write_capture(instance)
        dest = instance.root / REL
        dest.parent.mkdir(parents=True)
        dest.write_bytes(DATA)
        result = reconcile(instance, FakeGithub(asset_status=404).seams())
        assert result.materialized == 1
        assert result.written == (REL, self.CAPTURE)

    def test_a_file_an_interrupted_run_fetched_is_named(self, instance):
        write_capture(instance)
        dest = instance.root / REL
        dest.parent.mkdir(parents=True)
        dest.write_bytes(DATA)
        gh = FakeGithub()
        assert reconcile(instance, gh.seams()).written == (REL, self.CAPTURE)
        assert gh.downloads == 0

    def test_two_captures_of_one_asset_name_its_file_once(self, instance):
        write_capture(instance)
        write_capture(instance, "20260818-101531.md")
        result = reconcile(instance, FakeGithub().seams())
        assert result.written == (REL, self.CAPTURE, "inbox/20260818-101531.md")

    def test_a_file_that_is_no_lfs_pointer_is_not_to_be_committed(self, instance):
        write_capture(instance)
        result = reconcile(instance, FakeGithub(lfs_ok=False).seams())
        assert result.written == ()

    def test_nothing_staged_writes_nothing(self, instance):
        write_capture(instance, asset=None)
        assert reconcile(instance, FakeGithub().seams()).written == ()


class TestAFileThatDidNotStage:
    """What git holds after a raw binary was staged, over real git with no LFS filter."""

    @pytest.fixture
    def staged(self, instance, own_git, monkeypatch) -> Instance:
        (instance.root / ".gitattributes").write_text("media/** filter=lfs -text\n")
        write_capture(instance)
        own_git(instance.root, "init", "-q")
        own_git(instance.root, "add", "-A")
        own_git(instance.root, "commit", "-q", "-m", "first")
        monkeypatch.chdir(instance.root)
        return instance

    @staticmethod
    def seams(gh: FakeGithub) -> GithubSeams:
        def git(args):
            return gh.git(args) if args[0] == "config" else _run_git(args)

        return dataclasses.replace(gh.seams(), git=git)

    def test_it_is_gone_from_the_disk_and_the_index_and_fetched_again(self, staged):
        gh = FakeGithub()
        result = reconcile(staged, self.seams(gh))
        assert [failure.capture for failure in result.failures] == ["20260818-101530.md"]
        assert _run_git(["status", "--porcelain", "--untracked-files=all"]) == (0, "")
        assert not (staged.root / REL).parent.exists()
        reconcile(staged, self.seams(gh))
        assert gh.downloads == 2

    def test_one_already_committed_comes_back_as_it_was(self, staged, own_git):
        # Another machine's run committed it as its pointer, and died before
        # the capture was repointed.
        pointer = "version https://git-lfs.github.com/spec/v1\nsize 1\n"
        (staged.root / REL).parent.mkdir(parents=True)
        (staged.root / REL).write_text(pointer)
        own_git(staged.root, "add", "-A")
        own_git(staged.root, "commit", "-q", "-m", "recovered")
        reconcile(staged, self.seams(FakeGithub()))
        assert (staged.root / REL).read_text() == pointer
        assert _run_git(["status", "--porcelain", "--untracked-files=all"]) == (0, "")


class TestInterruption:
    """The release checks run after assets are deleted, so an error there loses nothing."""

    @pytest.fixture
    def offline(self) -> FakeGithub:
        """GitHub dropping out once the captures are in, at the release lookup."""

        class Dropping(FakeGithub):
            def api(self, url, token, method="GET", data=None):
                if url == RELEASE_URL:
                    raise urllib.error.URLError("network is down")
                return super().api(url, token, method, data)

        return Dropping()

    def test_the_result_still_says_what_has_to_be_committed(self, instance, offline):
        capture = write_capture(instance)
        result = reconcile(instance, offline.seams())
        assert offline.deleted == [ASSET_URL]
        assert (result.materialized, result.exit_code) == (1, 1)
        assert result.written == (REL, f"inbox/{capture.name}")
        assert isinstance(result.interruption, urllib.error.URLError)
        assert result.failures == (
            InboxFailure(capture=None, why="<urlopen error network is down>"),
        )

    def test_an_error_with_no_words_is_named_by_its_class(self, instance):
        class TimingOut(FakeGithub):
            def api(self, url, token, method="GET", data=None):  # noqa: ARG002 — the seam's shape
                raise TimeoutError

        write_capture(instance, asset=None)
        [failure] = reconcile(instance, TimingOut().seams()).failures
        assert failure.why == "TimeoutError"

    @pytest.mark.usefixtures("no_directives_pending")
    def test_the_command_exits_on_the_error_itself(self, instance, offline, monkeypatch, capsys):
        write_capture(instance)
        monkeypatch.chdir(instance.root)
        monkeypatch.setattr("dex_engine.inbox.default_seams", offline.seams)
        with pytest.raises(SystemExit) as exited:
            main([])
        assert exited.value.code == "dex-inbox: <urlopen error network is down>"
        assert "commit and push the materialized media now" in offline.lines[-1]
        assert capsys.readouterr().out == ""


class TestEnsure:
    def test_ensure_without_auth_fails_loud(self, instance):
        gh = FakeGithub()
        assert ensure(instance, gh.seams(token=None)) == 1
        assert "need GitHub auth" in gh.out

    def test_ensure_present_release(self, instance):
        gh = FakeGithub()
        assert ensure(instance, gh.seams()) == 0
        assert "inbox release present" in gh.out

    def test_ensure_creates_missing_release(self, instance):
        gh = FakeGithub(release_status=404)
        assert ensure(instance, gh.seams()) == 0
        assert "created inbox release" in gh.out

    def test_ensure_surfaces_lookup_failures(self, instance):
        gh = FakeGithub(release_status=500)
        assert ensure(instance, gh.seams()) == 1
        assert "release lookup" in gh.out


class TestRunGit:
    def test_binary_blob_stdout_decodes_tolerantly(self, tmp_path, monkeypatch):
        # `cat-file -p` on a raw binary staged blob is the exact case the
        # LFS pointer check probes; it must yield a comparable string, not
        # a UnicodeDecodeError.
        monkeypatch.chdir(tmp_path)
        subprocess.run(["git", "init", "-q"], check=True)  # noqa: S607 — git resolves via PATH like every dev tool
        (tmp_path / "blob.bin").write_bytes(b"\xff\xd8\xff\xe0 raw binary")
        subprocess.run(["git", "add", "blob.bin"], check=True)  # noqa: S607 — git resolves via PATH like every dev tool
        code, staged = _run_git(["cat-file", "-p", ":blob.bin"])
        assert code == 0
        assert not staged.startswith("version https://git-lfs")


class TestRealHttpSeams:
    """The two live urllib sites, against a real socket that hangs up mid-body.

    ``main`` reports ``OSError``/``ValueError``/``RuntimeError`` as a stated
    failure; ``http.client``'s protocol errors are none of those, so an
    unnormalized truncated read reaches the operator as a traceback.
    """

    def test_a_truncated_api_read_arrives_as_a_reportable_error(self):
        with truncating_server() as url, pytest.raises(OSError) as caught:  # noqa: PT011 — the OSError shape IS the assertion
            _api_request(url, "token")
        assert "truncated response body" in str(caught.value)

    def test_a_truncated_asset_download_arrives_as_a_reportable_error(self):
        with truncating_server() as url, pytest.raises(OSError) as caught:  # noqa: PT011 — the OSError shape IS the assertion
            _download_asset(url, "token")
        assert "truncated response body" in str(caught.value)

    def test_a_truncated_read_after_the_redirect_arrives_the_same_way(self):
        # The asset path's own 302 follow — a second urlopen, and the one
        # that carries the large download.
        with (
            truncating_server(redirect_first=True) as url,
            pytest.raises(OSError) as caught,  # noqa: PT011 — the OSError shape IS the assertion
        ):
            _download_asset(url, "token")
        assert "truncated response body" in str(caught.value)


class TestParser:
    def test_bare_and_ensure(self):
        assert build_parser().parse_args([]).command is None
        assert build_parser().parse_args(["ensure"]).command == "ensure"

    def test_unknown_command_is_loud(self):
        with pytest.raises(SystemExit):
            build_parser().parse_args(["reconcile-harder"])

    @pytest.mark.usefixtures("no_directives_pending")
    def test_main_exits_with_a_message_not_a_traceback(self, instance, monkeypatch):
        monkeypatch.chdir(instance.root)

        def boom(_instance, _seams):
            raise OSError("disk trouble")

        monkeypatch.setattr("dex_engine.inbox.reconcile", boom)
        with pytest.raises(SystemExit) as excinfo:
            main([])
        assert "dex-inbox: disk trouble" in str(excinfo.value)


@pytest.mark.usefixtures("no_directives_pending")
class TestMain:
    @pytest.fixture
    def verb(self, instance, monkeypatch):
        """Stand in for one verb: record what main hands it, answer with ``code``."""

        def use(name: str, code: int) -> list[tuple[Instance, GithubSeams]]:
            calls: list[tuple[Instance, GithubSeams]] = []

            def fake(given: Instance, seams: GithubSeams) -> InboxResult | int:
                calls.append((given, seams))
                return code if name == "ensure" else InboxResult(exit_code=code)

            monkeypatch.setattr(f"dex_engine.inbox.{name}", fake)
            monkeypatch.chdir(instance.root)
            return calls

        return use

    @pytest.mark.parametrize(("argv", "name"), [([], "reconcile"), (["ensure"], "ensure")])
    def test_the_verb_gets_the_instance_at_cwd_and_its_code_is_the_exit(
        self, verb, instance, argv, name
    ):
        calls = verb(name, 3)
        with pytest.raises(SystemExit) as exited:
            main(argv)
        assert exited.value.code == 3
        [(given, seams)] = calls
        assert given.root == instance.root
        assert isinstance(seams, GithubSeams)

    def test_a_clean_reconcile_returns_without_exiting(self, verb):
        calls = verb("reconcile", 0)
        main([])
        assert len(calls) == 1


class TestCaptureShape:
    def test_capture_protocol_shape_round_trips(self, instance):
        # docs/capture.md's binary-capture shape, byte-for-byte as the
        # shortcut writes it — the frontmatter rewrite must preserve the note.
        raw = f"---\nasset: {ASSET_URL}\nname: {NAME}\n---\n\nwhy this caught my eye\n"
        path = instance.root / "inbox" / "20260818-101530.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text(raw)
        gh = FakeGithub()
        reconcile(instance, gh.seams())
        fm, body = parse_capture(path.read_text())
        assert fm == {"media": REL}
        assert body == "why this caught my eye\n"

    def test_extra_frontmatter_keys_survive_the_rewrite(self, instance):
        raw = f"---\nasset: {ASSET_URL}\nname: {NAME}\nfrom: phone\n---\n\nnote\n"
        path = instance.root / "inbox" / "20260818-101530.md"
        path.parent.mkdir(exist_ok=True)
        path.write_text(raw)
        gh = FakeGithub()
        reconcile(instance, gh.seams())
        fm, _ = parse_capture(path.read_text())
        assert fm == {"media": REL, "from": "phone"}

    def test_crashed_pointer_rewrite_keeps_the_original_capture(self, tmp_path, monkeypatch):
        # By rewrite time the release asset is already deleted — a crash
        # mid-write must never leave a truncated capture as the only copy.
        original = f"---\nasset: {ASSET_URL}\nname: {NAME}\n---\n\nwhy this caught my eye\n"
        path = tmp_path / "20260818-101530.md"
        path.write_text(original)
        real = os.fdopen

        def failing(fd, *args, **kwargs):
            real(fd, *args, **kwargs).close()
            raise OSError(28, "No space left on device")

        monkeypatch.setattr("dex_engine.atomic.os.fdopen", failing)
        frontmatter = {"asset": ASSET_URL, "name": NAME}
        with pytest.raises(OSError, match="No space left"):
            _rewrite_pointer(path, frontmatter, REL, "why this caught my eye")
        assert path.read_text() == original
        assert [p.name for p in tmp_path.iterdir()] == [path.name]
