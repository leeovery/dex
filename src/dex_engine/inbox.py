"""dex-inbox: reconcile the capture inbox — materialize staged binary captures.

Every capture is one ``.md`` file in ``inbox/``. Text captures carry a URL
and/or note in the body. A capture that arrived with a binary (image, PDF,
any file) additionally carries frontmatter naming a release asset staged on
the instance's standing ``inbox`` release::

    ---
    asset: https://api.github.com/repos/OWNER/REPO/releases/assets/123
    name: 20260818-101530.jpg
    ---
    why this caught my eye

Run from the instance root (``bin/dex inbox``), reconcile:

  1. downloads each staged asset to ``media/<item-id>/<name>``
     (item-id = sha1("asset/<asset-id>")[:6], the asset id being the number
     that ends its URL — the id ``enrich item new`` uses),
  2. git-adds it so the LFS clean filter applies (and verifies it did),
  3. deletes the release asset,
  4. rewrites the capture frontmatter to ``media: media/<item-id>/<name>``.

The materialization sequence is device-tested — every step's order is
load-bearing: the LFS check happens BEFORE the asset delete (a file that
failed to stage as an LFS pointer must not lose its only remote copy), and
the pointer rewrite happens after, so an interrupted run re-enters cleanly.
Once anything materialized, the repo copy is the ONLY copy — the output says
to commit and push immediately.

Text captures pass through untouched. Idempotent; run it at the top of every
session. ``bin/dex inbox ensure`` creates the standing release if missing
(one-time per instance; reconcile runs also self-heal it).

Auth: GITHUB_TOKEN env var, else ``gh auth token``. Only required when there
are staged assets to move (or for ``ensure``).
"""

import argparse
import contextlib
import hashlib
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from email.message import Message as HTTPMessage

from . import atomic
from .directives import refuse_while_pending
from .drivers.transport import normalize_httplib_errors
from .origin import github_repo
from .pipeline.capture import parse_capture
from .pipeline.detect import sniff_format
from .pipeline.types import Instance

__all__ = [
    "GithubSeams",
    "InboxFailure",
    "InboxResult",
    "build_parser",
    "default_seams",
    "ensure",
    "main",
    "parse_capture",
    "reconcile",
]

API = "https://api.github.com"
TAG = "inbox"
UA = "dex-engine-inbox"

_ASSET_URL_RE = re.compile(r"https://api\.github\.com/repos/([^/]+/[^/]+)/releases/assets/(\d+)")


class ApiCall(Protocol):
    """One GitHub API request; HTTP errors return their status, never raise."""

    def __call__(
        self, url: str, token: str, method: str = "GET", data: dict[str, str | bool] | None = None
    ) -> tuple[int, dict[str, object] | None]:
        """Request ``url``; relative paths resolve against the API root."""
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class GithubSeams:
    """The seams between inbox and the world: all injected, all fakeable.

    ``api`` speaks the GitHub REST API; ``download`` fetches one asset's
    bytes; ``git`` runs a git subcommand returning ``(returncode, stdout)``;
    ``token`` resolves auth (env, then gh); ``echo`` is where progress goes.
    """

    api: ApiCall
    download: Callable[[str, str], bytes]
    git: Callable[[list[str]], tuple[int, str]]
    token: Callable[[], str | None]
    echo: Callable[[str], None] = print


@dataclass(frozen=True, slots=True, kw_only=True)
class InboxFailure:
    """One thing a reconcile could not do, and why.

    ``capture`` is the capture file's name, or ``None`` when no one capture
    is at fault: no GitHub auth for the staged ones, the standing release,
    or an error that cut the reconcile short. ``lost`` says no later
    reconcile can do better: the capture names no file at all. ``missing``
    says the file is neither on the inbox release, which the same token can
    read, nor here, though another machine may yet push it. ``unstaged``
    says git did not take the file as an LFS pointer, as it takes none on a
    machine or in a clone git-lfs is not set up for.
    """

    capture: str | None
    why: str
    lost: bool = False
    missing: bool = False
    unstaged: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class InboxResult:
    """What one reconcile found and did.

    Attributes:
        materialized: How many staged captures now point at a file in the
            repo: those whose asset it brought in, and those whose asset was
            already gone and file already here, so only the pointer moved.
        written: The root-relative paths that need committing, each once:
            every media file that staged as an LFS pointer, whether this
            run or an interrupted one fetched it, every one already here
            whose asset is gone, and every capture repointed. This, never
            ``materialized``, says whether there is something to commit: a
            capture can fail after its asset is deleted, leaving a media
            file that is the only copy and a count of 0. A file that did
            not stage as an LFS pointer is absent, and gone from the disk
            and the index too, because committing it would put the binary
            in git history while its asset still stands.
        captures: How many capture files the inbox holds.
        failures: What failed, in the order it was met.
        notes: What the owner may want to act on and failed nothing: a
            release asset that would not delete, stray assets, and the
            release checks it had to skip.
        exit_code: The process exit code, 1 when anything failed.
        interruption: The error that cut the release checks short, also
            among ``failures``. Carried here rather than raised, so the
            paths above still reach a caller that must commit them.
    """

    materialized: int = 0
    written: tuple[str, ...] = ()
    captures: int = 0
    failures: tuple[InboxFailure, ...] = ()
    notes: tuple[str, ...] = ()
    exit_code: int = 0
    interruption: Exception | None = None


# ---------------------------------------------------------------------------
# Production seams
# ---------------------------------------------------------------------------


def _resolve_token() -> str | None:
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        return token
    try:
        completed = subprocess.run(
            ["gh", "auth", "token"],  # noqa: S607 — gh resolves via PATH like every dev tool
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode == 0 and completed.stdout.strip():
        return completed.stdout.strip()
    return None


def _run_git(args: list[str]) -> tuple[int, str]:
    completed = subprocess.run(  # noqa: S603 — engine-built args, no shell
        ["git", *args],  # noqa: S607 — git resolves via PATH like every dev tool
        capture_output=True,
        check=False,
    )
    # Decoded tolerantly, never text=True: `cat-file -p` on a raw binary
    # staged blob — the very case the LFS pointer check exists to catch —
    # must yield a comparable string, not a UnicodeDecodeError.
    return completed.returncode, completed.stdout.decode("utf-8", "replace")


def _api_request(
    url: str, token: str, method: str = "GET", data: dict[str, str | bool] | None = None
) -> tuple[int, dict[str, object] | None]:
    if not url.startswith("http"):
        url = API + url
    body = json.dumps(data).encode() if data is not None else None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": UA,
    }
    if body:
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=body, method=method, headers=headers)  # noqa: S310 — https-only API root
    # The same seam guard the drivers' transport uses: `http.client`'s
    # protocol failures are not OSErrors, and main()'s wrapper catches
    # OSError — an unguarded IncompleteRead reaches the operator as a
    # traceback instead of a `dex-inbox: ...` line.
    with normalize_httplib_errors():
        try:
            with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
                raw = response.read()
                return response.status, (json.loads(raw) if raw else None)
        except urllib.error.HTTPError as e:
            return e.code, None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A handler that refuses redirects — the caller re-follows without auth."""

    def redirect_request(  # noqa: PLR0913, PLR0917 — urllib's fixed override signature
        self,
        req: urllib.request.Request,  # noqa: ARG002 — the refusal ignores the redirect
        fp: "IO[bytes]",  # noqa: ARG002
        code: int,  # noqa: ARG002
        msg: str,  # noqa: ARG002
        headers: "HTTPMessage",  # noqa: ARG002
        newurl: str,  # noqa: ARG002
    ) -> urllib.request.Request | None:
        """Refuse the redirect so it surfaces as the HTTPError handled above."""
        return None


def _download_asset(asset_url: str, token: str) -> bytes:
    # GitHub 302-redirects asset downloads to a signed storage URL that
    # rejects requests carrying an Authorization header — follow without it.
    request = urllib.request.Request(  # noqa: S310 — asset URLs are validated https API URLs
        asset_url,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/octet-stream",
            "User-Agent": UA,
        },
    )
    opener = urllib.request.build_opener(_NoRedirect)
    # An asset read is the large-download shape: the server hanging up
    # mid-body raises IncompleteRead, which is not an OSError and so would
    # escape main()'s wrapper as a traceback rather than a stated failure.
    with normalize_httplib_errors():
        try:
            with opener.open(request, timeout=120) as response:
                return response.read()
        except urllib.error.HTTPError as e:
            target = e.headers.get("Location")
            if e.code in (301, 302, 303, 307, 308) and target:
                location = urllib.request.Request(  # noqa: S310 — the API's signed redirect target
                    target, headers={"User-Agent": UA}
                )
                with urllib.request.urlopen(location, timeout=600) as response:  # noqa: S310
                    return response.read()
            raise


def default_seams() -> GithubSeams:
    """The production seams: real API, real git, env/gh token, print."""
    return GithubSeams(
        api=_api_request,
        download=_download_asset,
        git=_run_git,
        token=_resolve_token,
    )


# ---------------------------------------------------------------------------
# Capture files
# ---------------------------------------------------------------------------


def _rewrite_pointer(path: Path, frontmatter: dict[str, str], rel: str, body: str) -> None:
    keep = {k: v for k, v in frontmatter.items() if k not in ("asset", "name")}
    lines = ["---", f"media: {rel}", *(f"{k}: {v}" for k, v in keep.items()), "---"]
    text = "\n".join(lines) + "\n"
    if body.strip():
        text += "\n" + body.rstrip("\n") + "\n"
    # Atomic: the release asset is already deleted by the time this runs — a
    # crash mid-write must never leave a truncated capture as the only copy.
    atomic.write_text(path, text)


# ---------------------------------------------------------------------------
# Materialization — the device-tested sequence; order is load-bearing.
# ---------------------------------------------------------------------------


def _media_path(asset_id: str, name: str) -> str:
    """Where a staged asset materializes: ``media/<item-id>/<name>``.

    Keyed by the asset, never the file name: one name is staged again and
    again (a generic ``screenshot.png``), and a directory shared with an
    earlier capture would pass that capture's bytes off as the new one's,
    or overwrite them.
    """
    item_id = hashlib.sha1(f"asset/{asset_id}".encode()).hexdigest()[:6]  # noqa: S324 — content key, not a security context
    return f"media/{item_id}/{name}"


@dataclass(frozen=True, slots=True, kw_only=True)
class _Reconcile:
    """One reconcile run over the instance's inbox."""

    instance: Instance
    seams: GithubSeams
    failures: list[InboxFailure] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    written: list[str] = field(default_factory=list)

    def fail_capture(
        self,
        path: Path,
        why: str,
        *,
        lost: bool = False,
        missing: bool = False,
        unstaged: bool = False,
    ) -> bool:
        """Say and record why one capture failed; False, for the caller to return."""
        self.seams.echo(f"  FAIL {path.name}: {why}")
        self.failures.append(
            InboxFailure(capture=path.name, why=why, lost=lost, missing=missing, unstaged=unstaged)
        )
        return False

    def fail_release(self, why: str) -> None:
        """Say and record why the standing release could not be checked or made."""
        self.seams.echo(f"FAIL: {why}")
        self.failures.append(InboxFailure(capture=None, why=why))

    def materialize(self, path: Path, frontmatter: dict[str, str], body: str, token: str) -> bool:
        asset_url = frontmatter["asset"]
        asset = _ASSET_URL_RE.fullmatch(asset_url)
        if asset is None:
            return self.fail_capture(
                path,
                f"malformed asset URL {asset_url!r} — the capture "
                f"client's upload step likely failed; the binary may be lost",
                lost=True,
            )
        status, meta = self.seams.api(asset_url, token)
        name = frontmatter.get("name") or (str(meta["name"]) if meta else "")
        if not name:
            return self.fail_capture(
                path,
                f"pointer has no name and asset lookup returned {status}",
                missing=status == 404 and self._off_the_release(asset, token),  # noqa: PLR2004 — HTTP status codes are self-naming
            )
        rel = _media_path(asset[2], name)
        dest = self.instance.root / rel

        if status == 404:  # noqa: PLR2004 — HTTP status codes are self-naming
            return self._already_gone(path, frontmatter, rel, body, asset, token)
        if status != 200 or meta is None:  # noqa: PLR2004 — HTTP status codes are self-naming
            return self.fail_capture(path, f"asset lookup returned {status}")
        if not self._fetched(path, asset_url, token, dest, int(str(meta["size"]))):
            return False
        return self._promote(path, frontmatter, rel, dest, body, asset_url, token)

    def _already_gone(  # noqa: PLR0913, PLR0917 — says where the file went, by all that names it
        self,
        path: Path,
        frontmatter: dict[str, str],
        rel: str,
        body: str,
        asset: re.Match[str],
        token: str,
    ) -> bool:
        """A 404'd asset: fine if the file already landed, loud otherwise."""
        if (self.instance.root / rel).exists():
            self.written.append(rel)
            self._repoint(path, frontmatter, rel, body)
            self.seams.echo(f"  ok {path.name}: asset already ingested; pointer updated")
            return True
        return self.fail_capture(
            path,
            f"asset is gone and {rel} doesn't exist locally "
            f"— did a prior ingest on another machine push this? git pull first.",
            missing=self._off_the_release(asset, token),
        )

    def _off_the_release(self, asset: re.Match[str], token: str) -> bool:
        """Whether an asset that answered 404 is gone, and not only out of this token's sight.

        GitHub answers 404 for anything in a private repository the token
        may not see, so its word on one asset proves nothing until the same
        token has read the release the asset was on.
        """
        repo, asset_id = asset.groups()
        status, release = self.seams.api(f"/repos/{repo}/releases/tags/{TAG}", token)
        if status != 200 or release is None:  # noqa: PLR2004 — HTTP status codes are self-naming
            return False
        assets = release.get("assets")
        listed = assets if isinstance(assets, list) else []
        return not any(isinstance(a, dict) and str(a.get("id")) == asset_id for a in listed)

    def _fetched(self, path: Path, asset_url: str, token: str, dest: Path, size: int) -> bool:
        """Ensure the asset's bytes are on disk, size-verified.

        A file already at ``dest`` is this asset's own download from an
        interrupted run — the directory is the asset's alone, and the write
        is atomic — so a matching size is the whole check.
        """
        if dest.exists() and dest.stat().st_size == size:
            return True
        data = self.seams.download(asset_url, token)
        if len(data) != size:
            return self.fail_capture(path, f"downloaded {len(data)} bytes, expected {size}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        atomic.write_bytes(dest, data)
        return True

    def _promote(  # noqa: PLR0913, PLR0917 — the tail of the sequence needs the whole capture context
        self,
        path: Path,
        frontmatter: dict[str, str],
        rel: str,
        dest: Path,
        body: str,
        asset_url: str,
        token: str,
    ) -> bool:
        """LFS-verify, delete the asset, rewrite the pointer — in that order.

        LFS verification comes BEFORE the asset delete: a binary that did not
        stage as an LFS pointer must keep its remote copy.
        """
        echo = self.seams.echo
        if not self._lfs_staged(rel):
            self._undo_download(rel, dest)
            return self.fail_capture(
                path,
                f"{rel} did not stage as an LFS pointer — check "
                f".gitattributes covers media/** and `git lfs install` has run. "
                f"Asset NOT deleted.",
                unstaged=True,
            )
        # Before the delete: whatever fails from here on, this may be the only copy.
        self.written.append(rel)
        status, _ = self.seams.api(asset_url, token, method="DELETE")
        if status not in (204, 404):
            note = (
                f"{path.name}: asset delete returned {status} — remove it from "
                f"the inbox release by hand"
            )
            echo(f"  warn {note}")
            self.notes.append(note)
        self._repoint(path, frontmatter, rel, body)
        echo(f"  ok {path.name} -> {rel}")
        _note_document_format(dest, echo=echo)
        return True

    def _undo_download(self, rel: str, dest: Path) -> None:
        """Take a download that is no LFS pointer off the disk and out of the index.

        Left there, whoever commits the tree next puts the raw binary into
        git history. Its asset still stands, so the next reconcile fetches
        it again. A file already committed at that path comes back as it was.
        """
        self.seams.git(["reset", "--quiet", "--", rel])
        dest.unlink(missing_ok=True)
        self.seams.git(["checkout", "--quiet", "--", rel])
        with contextlib.suppress(OSError):
            dest.parent.rmdir()

    def _repoint(self, path: Path, frontmatter: dict[str, str], rel: str, body: str) -> None:
        _rewrite_pointer(path, frontmatter, rel, body)
        self.written.append(str(path.relative_to(self.instance.root)))

    def _lfs_staged(self, rel: str) -> bool:
        code, attr = self.seams.git(["check-attr", "filter", "--", rel])
        if code != 0 or not attr.strip().endswith("lfs"):
            return False
        code, _ = self.seams.git(["add", "--", rel])
        if code != 0:
            return False
        _, staged = self.seams.git(["cat-file", "-p", f":{rel}"])
        return staged.startswith("version https://git-lfs")

    def repo(self) -> str | None:
        # The stored URL: `remote get-url` expands insteadOf rewrites, and the
        # inbox release lives on GitHub however this machine fetches.
        code, out = self.seams.git(["config", "--get", "remote.origin.url"])
        return github_repo(out) if code == 0 else None


def _note_document_format(dest: Path, *, echo: Callable[[str], None]) -> None:
    """Announce a document-format capture's routing at inbox time.

    Materialized files feed the pipeline: a document capture becomes a
    ``file:`` work unit when its corpus item is created — ``enrich run``
    seeds it from the item's ``media:`` list (format detect → extract
    queue). The item id does not exist at materialization time, so the
    ledger write happens there; this hook is the detection half, so the
    operator sees the routing decision now. Never fatal — but the net is
    the ONE expected failure (an unreadable file), not a broad except: a
    ``sniff_format`` crash here is an engine bug that must stay loud.
    """
    try:
        data = dest.read_bytes()
    except OSError:
        return
    fmt = sniff_format(data, name=dest.name)
    if fmt is not None:
        echo(
            f"  note {dest.name}: {fmt.value} document — queues for extraction "
            f"at the next enrich run (via the item's media list)"
        )


# ---------------------------------------------------------------------------
# The standing inbox release
# ---------------------------------------------------------------------------


def _ensure_release(
    reconciler: _Reconcile, repo: str, token: str, *, quiet_if_present: bool = False
) -> dict[str, object] | None:
    echo = reconciler.seams.echo
    status, release = reconciler.seams.api(f"/repos/{repo}/releases/tags/{TAG}", token)
    if status == 200:  # noqa: PLR2004 — HTTP status codes are self-naming
        if not quiet_if_present:
            echo(f"inbox release present on {repo}")
        return release
    if status != 404:  # noqa: PLR2004 — HTTP status codes are self-naming
        reconciler.fail_release(f"release lookup on {repo} returned {status}")
        return None
    status, release = reconciler.seams.api(
        f"/repos/{repo}/releases",
        token,
        method="POST",
        data={
            "tag_name": TAG,
            "name": "Capture inbox",
            "prerelease": True,
            "body": "Staging area for Send To Dex binary captures. Assets are "
            "moved into media/ (LFS) at ingest and deleted.",
        },
    )
    if status == 201:  # noqa: PLR2004 — HTTP status codes are self-naming
        echo(f"created inbox release on {repo}")
        return release
    reconciler.fail_release(f"creating inbox release on {repo} returned {status}")
    return None


def _report_orphans(reconciler: _Reconcile, repo: str, token: str) -> None:
    """Assets on the release with no capture pointer: a failed or in-flight capture."""
    echo = reconciler.seams.echo
    status, release = reconciler.seams.api(f"/repos/{repo}/releases/tags/{TAG}", token)
    if status != 200 or release is None:  # noqa: PLR2004 — HTTP status codes are self-naming
        return
    assets = release.get("assets")
    if not isinstance(assets, list) or not assets:
        return
    referenced: set[int] = set()
    inbox_dir = reconciler.instance.inbox_dir
    for path in inbox_dir.glob("*.md"):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue  # already reported as FAIL by the reconcile loop
        frontmatter, _ = parse_capture(text)
        match = re.search(r"/assets/(\d+)$", frontmatter.get("asset", ""))
        if match:
            referenced.add(int(match.group(1)))
    stray = [a for a in assets if isinstance(a, dict) and a.get("id") not in referenced]
    if stray:
        found = (
            f"{len(stray)} asset(s) on the inbox release have no capture "
            f"pointer (a capture may have failed after upload, or is in flight):"
        )
        named = [
            f"{asset.get('name')} ({asset.get('size')} bytes) — {asset.get('url')}"
            for asset in stray
        ]
        echo(f"note: {found}")
        for line in named:
            echo(f"  {line}")
        reconciler.notes.append(f"{found} {'; '.join(named)}")


# ---------------------------------------------------------------------------
# The verbs
# ---------------------------------------------------------------------------


def ensure(instance: Instance, seams: GithubSeams) -> int:
    """Create the standing inbox release if missing (one-time per instance).

    Args:
        instance: The instance.
        seams: The GitHub/git seams.

    Returns:
        The process exit code.
    """
    reconciler = _Reconcile(instance=instance, seams=seams)
    token = seams.token()
    repo = reconciler.repo()
    if not token or not repo:
        seams.echo(
            "need GitHub auth (gh auth login, or GITHUB_TOKEN) and an origin remote on github.com"
        )
        return 1
    return 0 if _ensure_release(reconciler, repo, token) else 1


def reconcile(instance: Instance, seams: GithubSeams) -> InboxResult:
    """Reconcile the inbox: materialize every staged capture (the sequence above).

    Args:
        instance: The instance.
        seams: The GitHub/git seams.

    Returns:
        What it did and what failed. Its progress goes out through
        ``seams.echo`` as it happens. An error in the release checks, which
        run once files are in and their assets deleted, comes back as the
        result's ``interruption``; the CLI raises it.
    """
    echo = seams.echo
    inbox_dir = instance.inbox_dir
    if not inbox_dir.is_dir():
        echo("no inbox/ here — run from an instance root.")
        return InboxResult()
    reconciler = _Reconcile(instance=instance, seams=seams)
    captures = sorted(inbox_dir.glob("*.md"))
    staged: list[tuple[Path, dict[str, str], str]] = []
    for path in captures:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as e:
            # A capture that cannot even be read (raw bytes saved as .md,
            # a permissions accident) fails alone — never the reconcile.
            reconciler.fail_capture(path, f"unreadable capture ({e})")
            continue
        frontmatter, body = parse_capture(text)
        if "asset" in frontmatter:
            staged.append((path, frontmatter, body))
    unreadable = len(reconciler.failures)
    token = seams.token()
    repo = reconciler.repo()

    if staged and (not token or not repo):
        why = "staged assets need GitHub auth: install gh and `gh auth login`, or set GITHUB_TOKEN"
        echo(why)
        reconciler.failures.append(InboxFailure(capture=None, why=why))
        return _result(reconciler, captures=len(captures), clean=False)

    materialized = _materialize_all(reconciler, staged, token or "")
    if staged:
        echo(
            f"inbox: {materialized}/{len(staged)} staged asset(s) materialized; "
            f"{len(captures) - len(staged) - unreadable} text capture(s) untouched."
        )
    else:
        echo(f"inbox: {len(captures)} capture(s), none with staged assets.")
    if materialized:
        # Order-critical, stated with its reason: the release assets
        # are already deleted, so until this lands on the remote the repo
        # copy is the ONLY copy of those binaries.
        echo(
            "commit and push the materialized media now — the release assets are "
            "deleted, so the repo copy is the only copy until it is pushed."
        )
    interruption: Exception | None = None
    try:
        checked = _release_checks(reconciler, repo, token)
    except (OSError, ValueError, RuntimeError) as e:
        checked = False
        interruption = e
        why = str(e) or type(e).__name__
        reconciler.failures.append(InboxFailure(capture=None, why=why))
    return _result(
        reconciler,
        materialized=materialized,
        captures=len(captures),
        clean=checked and not reconciler.failures,
        interruption=interruption,
    )


def _result(
    reconciler: _Reconcile,
    *,
    captures: int,
    clean: bool,
    materialized: int = 0,
    interruption: Exception | None = None,
) -> InboxResult:
    return InboxResult(
        materialized=materialized,
        written=tuple(dict.fromkeys(reconciler.written)),
        captures=captures,
        failures=tuple(reconciler.failures),
        notes=tuple(reconciler.notes),
        exit_code=0 if clean else 1,
        interruption=interruption,
    )


def _materialize_all(
    reconciler: _Reconcile,
    staged: list[tuple[Path, dict[str, str], str]],
    token: str,
) -> int:
    """Materialize every staged capture; one bad capture never aborts the loop."""
    materialized = 0
    for path, frontmatter, body in staged:
        try:
            ok = reconciler.materialize(path, frontmatter, body, token)
        except (OSError, ValueError, KeyError) as e:
            ok = reconciler.fail_capture(path, str(e))
        if ok:
            materialized += 1
    return materialized


def _release_checks(reconciler: _Reconcile, repo: str | None, token: str | None) -> bool:
    """Self-heal the standing release and report orphaned assets, when possible.

    Skipping the checks is no failure; a release neither found nor made is.
    """
    if token and repo:
        if _ensure_release(reconciler, repo, token, quiet_if_present=True) is None:
            return False
        _report_orphans(reconciler, repo, token)
        return True
    # Two distinct causes, named apart — a misdiagnosis here sends the owner
    # to `gh auth login` when the fix is `git remote add origin`.
    if not token:
        why = "no GitHub auth here"
    else:
        why = "no origin remote on github.com — the release checks need one"
    note = f"{why} — the inbox-release and orphaned-asset checks were skipped, not passed."
    reconciler.seams.echo(f"note: {note}")
    reconciler.notes.append(note)
    return True


# ---------------------------------------------------------------------------
# CLI — parse, build, call; zero business logic
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """The argparse tree: dex-inbox [ensure]."""
    parser = argparse.ArgumentParser(
        prog="dex-inbox",
        description="Reconcile the capture inbox at cwd: materialize staged binary "
        "captures into media/ (LFS), delete the release assets. "
        "`ensure` creates the standing inbox release.",
    )
    parser.add_argument(
        "command",
        nargs="?",
        choices=["ensure"],
        default=None,
        help="ensure: create the standing inbox release if missing",
    )
    return parser


def _exit_code(result: InboxResult) -> int:
    """The reconcile's exit code, raising what cut it short."""
    if result.interruption is not None:
        raise result.interruption
    return result.exit_code


def main(argv: list[str] | None = None) -> None:
    """Parse, build the Instance and seams, reconcile (or ensure)."""
    args = build_parser().parse_args(argv)
    instance = Instance(root=Path.cwd())
    seams = default_seams()
    try:
        refuse_while_pending(instance.root)
        code = (
            ensure(instance, seams)
            if args.command == "ensure"
            else _exit_code(reconcile(instance, seams))
        )
    except (OSError, ValueError, RuntimeError) as e:
        sys.exit(f"dex-inbox: {e}")
    if code:
        sys.exit(code)


if __name__ == "__main__":
    main()
