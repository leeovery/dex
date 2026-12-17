"""dex-connect: put the launcher for this machine's instances in every chat client it has.

``bin/dex connect --instance <path> [--instance <path> …]`` — one ``dex``
server entry per client, so the owner can ask their dex from the desktop app's
chat and from any Claude Code session on the machine. A client that is not
installed is skipped, never asked about and never reported as a gap.

The launcher is deliberately version-free, and the same command whichever
client starts it. A tag in a config would be a second pin: sync bumps every
instance's ``.dex-engine-pin`` while the config stays frozen at the day it was
written, and nothing would say so. The command is an anchor instance's own
``bin/dex`` instead, so that instance's pin stays the one version authority and
the next launch runs whatever sync last pinned.

The two clients are written by different means, and the difference is the
point.

The **desktop app** owns a small JSON file it writes itself at first launch,
so writing is a merge into a live file and never a create; clobbering the
owner's other servers is the failure this command exists to prevent, which is
why the whole file is round-tripped and only one key is touched. Its entry
carries an explicit PATH because a GUI-spawned child inherits launchd's bare
PATH, which holds no Homebrew, and ``uvx`` inside the shim would never
resolve.

**Claude Code** is written by shelling out to ``claude mcp``, never by merging
its config in process. That file carries live session and project state and is
rewritten by every running session, so a read-modify-write from here can drop
a concurrent write — the one place where this codebase's "one serialization
boundary" loses to "another program owns this file and is writing to it right
now". Reading it is still safe, and the gap check does exactly that.

On macOS, Claude Code's entry is a URL, not a command: one shared server,
which a launchd job starts on the first connection, answers every session on
the machine, so a machine runs one server for all of them rather than one per
session. The job runs the anchor's shim, carries the installing shell's PATH
for the desktop app's reason, and is the record of what is served; the entry
is written only after the server has answered. Anywhere else the entry is the
stdio command, carrying no PATH: Claude Code inherits a real user PATH, and
freezing an install-day snapshot into the entry would be a downgrade, not
insurance.

One verified trap decides the write order: ``claude mcp add`` REFUSES a name
that already exists — it never replaces. Since re-running this command with a
different instance list is how the served set changes, an ``add`` alone would
fail every time but the first. Every write removes first, and the remove's own
exit code is ignored: removing a name that is not there is an error to that
CLI and the intended state to this one.

Sync moves a Mac connected before the shared server existed, with nobody
there to ask: where Claude Code's entry is the stdio launcher this command
wrote, serving the instance syncing, :func:`switch_code` installs the job from
that entry's own anchor and instances, waits for the answer, and only then
rewrites the entry, so the machine keeps a dex that works whatever fails. It
never raises: what it did comes back for the sync report and, when it failed,
for the engine's issue filer, because nobody reads a scheduled sync's report.
A failed move is remembered for a day, so a server that never answers costs
one sync its minute's wait rather than every sync of every instance; a newer
engine release, which may carry the fix, tries at once.
"""

import argparse
import contextlib
import datetime
import fcntl
import hashlib
import itertools
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple, Protocol

from dex_engine.atomic import write_text
from dex_engine.pin import pins_release
from dex_engine.pipeline import issues

from . import launchd
from .roster import build_roster

__all__ = [
    "CLIENTS",
    "SERVER",
    "Claude",
    "Switch",
    "SwitchFailure",
    "SwitchResult",
    "absence",
    "build_parser",
    "code_config_path",
    "connect",
    "connect_code",
    "connect_gaps",
    "default_config_path",
    "detect",
    "main",
    "server_entry",
    "switch_code",
    "switch_issue",
]

# The name the entry is filed under, and the name the owner sees in the client.
SERVER = "dex"

# The clients this knows how to write, in the order a summary lists them.
CLIENTS = ("desktop", "code")

# Each client as the summary names it, whatever became of it.
_NAMES = {"desktop": "desktop app", "code": "Claude Code"}

# Verified on a device; the only location that is. Every other platform is
# asked outright rather than guessed at, because a guess writes a file the app
# never reads and nothing says so.
_MACOS_CONFIG = "Library/Application Support/Claude/claude_desktop_config.json"


class AnswerCheck(Protocol):
    """Waits for the shared server to answer at ``address``, raising ValueError if it does not."""

    def __call__(self, address: str, *, home: Path | None) -> None:
        """Wait; ``home`` holds the job, and so the server's log."""
        ...


class Claude(Protocol):
    """Runs one ``claude mcp`` subcommand, raising ValueError when the CLI refuses it."""

    def __call__(self, *args: str) -> object:
        """Run ``claude mcp <args>``."""
        ...


class SwitchResult(StrEnum):
    """What the switch at sync did, when it did anything."""

    SWITCHED = "switched"
    RELOADED = "reloaded"
    FAILED = "failed"


class SwitchFailure(StrEnum):
    """Why the switch at sync failed: all its filed issue says about the machine."""

    JOB_LOAD_FAILED = "job-load-failed"
    NO_ANSWER = "no-answer"
    ENTRY_REWRITE_FAILED = "entry-rewrite-failed"
    ENTRY_LOST = "entry-lost"
    JOB_MISSING = "job-missing"
    ANCHOR_MISSING = "anchor-missing"
    RELOAD_FAILED = "reload-failed"
    CRASHED = "crashed"


@dataclass(frozen=True, slots=True)
class Switch:
    """What the switch at sync did.

    ``reason`` is set exactly when it failed, and ``error``, the exception's
    class name, only when it crashed.
    """

    result: SwitchResult
    reason: SwitchFailure | None = None
    error: str | None = None


# Claude Code's user-scope config. Written by `claude mcp add -s user` and only
# ever read here; CLAUDE_CONFIG_DIR relocates it, which is also the test seam.
_CODE_CONFIG = ".claude.json"

# Seconds one `claude mcp` call may take before it counts as having failed.
_CLI_TIMEOUT = 30.0

# How many times, and how far apart, Claude Code's config is read before one
# that will not parse is taken as unreadable rather than as caught mid-write.
_CONFIG_READS = 5
_CONFIG_REREAD = 0.1

# Held while a sync switches, so two instances syncing at once cannot both do it.
_SWITCH_LOCK = Path("Library/Caches/dex/shared-server-switch.lock")

# How long a failed move waits before the same engine release tries it again.
_SWITCH_RETRY = datetime.timedelta(hours=24)

# The fixed words a switch failure's fingerprint is drawn from, beside its reason.
_SWITCH_ISSUE = "shared-server-switch"


def default_config_path() -> Path:
    """The Claude desktop app's config file on macOS.

    Raises:
        ValueError: This is not macOS, where the location is unverified.
    """
    if sys.platform != "darwin":
        raise ValueError(
            "the Claude desktop config location is only known for macOS (this is "
            f"{sys.platform}) — pass --config with the path to this machine's "
            "claude_desktop_config.json"
        )
    return Path.home() / _MACOS_CONFIG


def code_config_path() -> Path:
    """Claude Code's user-scope config, wherever the CLI would write it."""
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home()) / _CODE_CONFIG


def absence(client: str, *, config: Path | None = None) -> str | None:
    """Why this client cannot be written on this machine, or ``None`` if it can.

    The reason is the owner's next move, so the three ways a client can be
    out of reach stay three answers: not installed, never launched, and — off
    macOS, where no config location is verified — not locatable without being
    told. Collapsing the last one into "not installed" would lose the only
    flag that fixes it.

    Args:
        client: One of :data:`CLIENTS`.
        config: The desktop config path to test; ``None`` resolves it.
    """
    if client == "code":
        if shutil.which("claude") is not None:
            return None
        return "no claude CLI on PATH — Claude Code is not installed here"
    if config is None:
        try:
            config = default_config_path()
        except ValueError as e:
            return str(e)
    # The app writes this file itself on first launch, so its absence means
    # the app has never run here — or was never installed.
    if config.is_file():
        return None
    return f"{config}: no such file — install the Claude desktop app and launch it once"


def detect(client: str, *, config: Path | None = None) -> bool:
    """Is this client on this machine at all?

    Absence is not an error and not a question: nothing is written for a
    client that is not here, and :func:`connect_gaps` stays silent about one.
    """
    return absence(client, config=config) is None


def _argv(anchor: Path, roots: Sequence[Path]) -> list[str]:
    """What a client executes: the anchor's shim, serving every root in order."""
    argv = [str(_shim(anchor)), "serve"]
    for root in roots:
        argv += ["--instance", str(root)]
    return argv


def server_entry(*, anchor: Path, roots: Sequence[Path], path: str | None) -> dict[str, object]:
    """The ``mcpServers.dex`` value: what the client runs, over what, with which PATH.

    Args:
        anchor: The instance whose shim launches the server — its pin is the
            version authority.
        roots: The instance roots to serve, absolute and resolved, in order.
        path: The PATH the client must spawn the command with, or ``None`` to
            let it inherit the one it has.

    Returns:
        The entry, ready to be filed under :data:`SERVER`.
    """
    command, *args = _argv(anchor, roots)
    entry: dict[str, object] = {"command": command, "args": args}
    if path is not None:
        entry["env"] = {"PATH": path}
    return entry


def connect(config: Path, *, anchor: Path, roots: Sequence[Path], path: str | None) -> str:
    """Merge the dex server entry into the desktop app's config at ``config``.

    Args:
        config: The client's config file, which must already exist.
        anchor: The instance whose ``bin/dex`` the client will run.
        roots: The instance roots to serve, absolute and resolved, in order.
        path: The PATH to write into the entry's environment, or ``None``.

    Returns:
        The one-line summary.

    Raises:
        ValueError: The file is absent, is not JSON, is not a JSON object, or
            holds an ``mcpServers`` that is not one. Nothing is written in any
            of those cases.
        OSError: The file could not be read or written.
    """
    data = _config(config)
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError(
            f"{config}: 'mcpServers' is not a JSON object, so there is nothing to merge "
            "into — nothing was written"
        )
    verb = "replaced" if SERVER in servers else "added"
    servers[SERVER] = server_entry(anchor=anchor, roots=roots, path=path)
    # The app's own formatting, so a re-serialized file reads as it did: two
    # spaces, and non-ASCII left as the characters it wrote rather than
    # escapes. Every key but ours makes this round trip, so it has to be the
    # owner's file that comes back, not a normalized one.
    write_text(config, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    return (
        f"{_NAMES['desktop']}: {verb} the '{SERVER}' server in {config} — {_served(roots)}, "
        f"launched through {_shim(anchor)}. Quit the app entirely (⌘Q) and relaunch it; "
        "it spawns the server at launch."
    )


def connect_code(  # noqa: PLR0913 — the seams are the signature: label, port, home, launchctl, answer
    *,
    anchor: Path,
    roots: Sequence[Path],
    label: str = launchd.LABEL,
    port: int = launchd.PORT,
    home: Path | None = None,
    launchctl: launchd.Launchctl = launchd.run_launchctl,
    answer: AnswerCheck = launchd.await_answer,
) -> str:
    """File the dex server in Claude Code's user scope, through its own CLI.

    On macOS the entry is the shared server: a launchd job runs the anchor's
    shim on demand, every session reaches it over HTTP, and the entry is
    written only once the server has answered, so a server that cannot start
    never replaces one that works. Anywhere else the entry is the stdio
    launcher every session starts its own copy of.

    Args:
        anchor: The instance whose ``bin/dex`` Claude Code will run.
        roots: The instance roots to serve, absolute and resolved, in order.
        label: The launchd job's label.
        port: The loopback port the shared server answers on.
        home: The home the job's plist and log go under; ``None`` is the real one.
        launchctl: Runs ``launchctl``.
        answer: Waits for the shared server to answer.

    Returns:
        The one-line summary.

    Raises:
        ValueError: The shared server would not start or answer, in which
            case the launchd job this found is put back — none, on a first
            connect — and Claude Code is not written; or the
            CLI is missing, or refused. The CLI's own stderr is its
            diagnostic — this adds nothing to a message the tool wrote about
            its own config.
    """
    verb = "replaced" if _entry(code_config_path()) is not None else "added"
    if sys.platform != "darwin":
        _file_code(SERVER, "--", *_argv(anchor, roots))
        return (
            f"{_NAMES['code']}: {verb} the '{SERVER}' server in user scope — {_served(roots)}, "
            f"launched through {_shim(anchor)}. New sessions pick it up; restart any that "
            "are open."
        )
    address = launchd.url(port)
    previous = launchd.saved(label, home)
    try:
        launchd.install(
            anchor, roots, path=_path(), label=label, port=port, home=home, launchctl=launchctl
        )
        answer(address, home=home)
    except (OSError, ValueError) as e:
        undone = _put_back(previous, label=label, home=home, launchctl=launchctl)
        raise ValueError(f"the shared dex server did not start ({e}) — {undone}") from None
    _file_code(*_http(address))
    return (
        f"{_NAMES['code']}: {verb} the '{SERVER}' server in user scope — one shared server at "
        f"{address} for {_served(roots)}, started on demand by launchd through "
        f"{_shim(anchor)}. New sessions pick it up; restart any that are open."
    )


def _put_back(
    previous: bytes | None, *, label: str, home: Path | None, launchctl: launchd.Launchctl
) -> str:
    """Return the machine to the launchd job it had before this connect, and say so.

    A re-run on a machine already switched had a working shared server, and
    Claude Code's entry still points at it, so it goes back rather than away.
    """
    try:
        launchd.restore(previous, label=label, home=home, launchctl=launchctl)
    except (OSError, ValueError) as e:
        if previous is None:
            return f"removing its launchd job failed too ({e}); nothing was written to Claude Code"
        return (
            f"putting the previous launchd job back failed too ({e}); Claude Code's entry "
            "was not changed"
        )
    if previous is None:
        return "its launchd job was removed and nothing was written to Claude Code"
    return (
        "the previous shared server's launchd job was put back and loaded, and Claude Code's "
        "entry was not changed"
    )


def _file_code(*add: str) -> None:
    """Remove the dex entry from Claude Code's user scope, then add it as ``add`` says.

    Remove before add: `add` refuses a name that already exists rather than
    replacing it, and re-running with a changed instance list is how the
    served set changes. The remove's exit code is ignored — "no such server"
    is an error to that CLI and exactly the state this wants.
    """
    _claude("remove", "-s", "user", SERVER, check=False)
    _claude("add", "-s", "user", *add)


def _http(address: str) -> tuple[str, ...]:
    """What ``claude mcp add`` takes to file the shared server's entry."""
    return ("--transport", "http", SERVER, address)


def _path() -> str:
    """The installing shell's PATH, for a server that launchd or a GUI app spawns.

    Either one hands its child launchd's bare PATH, where uvx does not exist.
    The entries one run alone puts there are left out and the rest kept in
    their order: uvx's environment of the release running this, under uv's
    cache, and the folders Claude Code makes for the session it runs in,
    under its config folder. Kept, they would make every run's job differ
    from the last, and a re-run from another session would restart a server
    that is answering sessions now.
    """
    per_run = _per_run_folders()
    entries = os.environ.get("PATH", os.defpath).split(os.pathsep)
    return os.pathsep.join(
        entry
        for entry in entries
        if not any(Path(entry).is_relative_to(folder) for folder in per_run)
    )


def _per_run_folders() -> tuple[Path, Path]:
    """The uv cache and Claude Code's config folder, each found as its own program finds it."""
    cache_home = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    uv_cache = Path(os.environ.get("UV_CACHE_DIR") or cache_home / "uv")
    claude = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    return uv_cache, claude


def _claude(*args: str, check: bool = True) -> str:
    """Run one ``claude mcp`` subcommand, or raise with what it said.

    Args:
        *args: The subcommand and its arguments, after ``claude mcp``.
        check: Whether a non-zero exit is a failure. The clearing remove
            passes ``False``: "no such server" is that CLI's error and this
            command's goal, and the two are not worth telling apart when the
            add that follows reports anything that actually went wrong.

    Raises:
        ValueError: The CLI is absent, or exited non-zero while ``check``.
    """
    binary = shutil.which("claude")
    if binary is None:
        raise ValueError("the claude CLI is not on PATH — nothing was written")
    argv = [binary, "mcp", *args]
    try:
        # No shell, and every argument is built here from the validated roster
        # — the owner's own --instance paths, never anything a fetch returned.
        done = subprocess.run(  # noqa: S603
            argv, capture_output=True, text=True, check=False, timeout=_CLI_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        # A hung CLI would hang an unattended sync with it; one that never
        # finished has failed, as one that exited non-zero has.
        done = subprocess.CompletedProcess(argv, 1, "", f"no answer in {_CLI_TIMEOUT:g} seconds")
    except OSError as e:
        raise ValueError(f"could not run the claude CLI ({e}) — nothing was written") from None
    if check and done.returncode != 0:
        detail = (done.stderr or done.stdout).strip() or f"exit {done.returncode}"
        raise ValueError(f"`claude mcp {' '.join(args)}` failed: {detail}")
    return done.stdout


def _served(roots: Sequence[Path]) -> str:
    """The roster as the summary states it."""
    return f"{len(roots)} instance(s) ({', '.join(root.name for root in roots)})"


def _shim(root: Path) -> Path:
    """The instance shim: the command a client runs, and the version authority."""
    return root / "bin" / "dex"


def _config(config: Path) -> dict[str, object]:
    """The client's config, parsed, or a refusal that leaves the file alone.

    Every failure here is reported rather than repaired: the file belongs to
    another application, and writing over one this command could not read
    would take the owner's other servers with it.

    Raises:
        ValueError: Absent, unparseable, or not a JSON object.
    """
    try:
        raw = config.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ValueError(
            f"{config}: no such file — the Claude desktop app writes it itself, so "
            "install the app and launch it once before connecting"
        ) from None
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"{config}: is not valid JSON ({e}) — nothing was written") from None
    if not isinstance(data, dict):
        raise ValueError(
            f"{config}: expected a JSON object, got {type(data).__name__} — nothing was written"
        )
    return data


def _servers(config: Path) -> dict[str, object] | None:
    """A client's ``mcpServers`` mapping, or ``None`` where nothing can be said.

    A read that never raises: it runs wherever sync runs, including machines
    with no chat client on them, and every unreadable shape means the same
    thing — a config ``connect`` itself would refuse, whose diagnosis belongs
    to the command someone asked for and not to a sync report.
    """
    try:
        data = _config(config)
    except (OSError, ValueError):
        return None
    servers = data.get("mcpServers", {})
    return servers if isinstance(servers, dict) else None


def _entry(config: Path) -> object | None:
    """This machine's dex server entry in ``config``, or ``None`` for no answer."""
    servers = _servers(config)
    return None if servers is None else servers.get(SERVER)


def connect_gaps(root: Path, *, config: Path | None = None) -> list[dict[str, str]]:
    """What stands between the instance at ``root`` and each client's chat.

    A read, never a write, and silent wherever it cannot be certain: this
    answers a report rather than a command, and it runs wherever sync runs —
    Linux boxes, cloud runners, machines with no chat client on them. An
    unknown config location, an absent file, one that is not JSON or not an
    object: each is no answer at all. A config this cannot read is a config
    ``connect`` would refuse, and saying so is ``connect``'s job in front of
    someone who asked for it, not a sync report's.

    Args:
        root: The instance root to look for.
        config: The desktop client config to read; ``None`` resolves the
            platform's known location.

    Returns:
        One ``{"client": …, "gap": …}`` per client with something to say, in
        :data:`CLIENTS` order. The gap is ``"unconnected"`` when a client
        holds no dex server at all, ``"unlisted"`` when its dex server does
        not serve ``root``, and ``"broken"`` when the command it would launch
        is no longer on disk — listing a root is not the same as being able to
        launch it, and a missing command fails inside a process that reports
        nothing back.
    """
    gaps = []
    for client in CLIENTS:
        if not detect(client, config=config):
            continue
        gap = _gap(root, _client_config(client, config))
        if gap is not None:
            gaps.append({"client": client, "gap": gap})
    return gaps


def _client_config(client: str, config: Path | None) -> Path | None:
    """The config file to read for one client, or ``None`` if its home is unknown."""
    if client == "code":
        return code_config_path()
    if config is not None:
        return config
    try:
        return default_config_path()
    except ValueError:
        return None


def _gap(root: Path, config: Path | None) -> str | None:
    """One client's gap, read from its config, silent wherever it cannot be sure."""
    if config is None:
        return None
    if not config.exists():
        # Only a present client reaches here, so an absent config is not an
        # absent client: Claude Code writes this file the first time a server
        # is added, and never having done so is exactly "unconnected".
        return "unconnected"
    servers = _servers(config)
    if servers is None:
        return None
    entry = servers.get(SERVER)
    return "unconnected" if entry is None else _entry_gap(root, entry)


def _entry_gap(root: Path, entry: object) -> str | None:
    """The gap one dex entry leaves: a stdio entry names its launcher, an HTTP one its job.

    An HTTP entry at any other URL is someone else's server, and says nothing.
    """
    if isinstance(entry, dict) and entry.get("type") == "http":
        return _shared_gap(root) if _is_shared(entry) else None
    if root.resolve() not in _served_roots(entry):
        return "unlisted"
    return None if _command(entry) else "broken"


def _is_shared(entry: object, port: int = launchd.PORT) -> bool:
    """Is this the shared server's own entry: HTTP, at this machine's port?"""
    return (
        isinstance(entry, dict)
        and entry.get("type") == "http"
        and entry.get("url") == launchd.url(port)
    )


def _shared_gap(root: Path) -> str | None:
    """The gap for the shared server's entry, read from the launchd job that serves it.

    The entry names only a URL, so what it serves and what it launches live in
    the job's plist.
    """
    job = launchd.read_job()
    if job is None:
        # The served list went with the file, and nothing listens without it.
        return "broken"
    if root.resolve() not in _resolved(job.roots):
        return "unlisted"
    return None if _shim(job.anchor).is_file() else "broken"


def _command(entry: object) -> bool:
    """Does the entry's command still exist on disk?"""
    if not isinstance(entry, dict):
        return False
    command = entry.get("command")
    return isinstance(command, str) and Path(command).is_file()


def _served_roots(entry: object) -> set[Path]:
    """The roots a stdio entry serves, read back as :func:`server_entry` writes them.

    The value is whatever stands in a file another application owns, so its
    shape is checked rather than trusted — and an entry that cannot be read
    serves no root this can name, which is the honest answer either way.
    """
    if not isinstance(entry, dict):
        return set()
    args = entry.get("args")
    if not isinstance(args, list):
        return set()
    return _resolved(_instance_flags(args))


def _instance_flags(args: Sequence[object]) -> list[str]:
    """The value of every ``--instance`` flag in a launcher's arguments, in order."""
    return [
        value
        for flag, value in itertools.pairwise(args)
        if flag == "--instance" and isinstance(value, str)
    ]


def _resolved(paths: Iterable[str | Path]) -> set[Path]:
    """Each path resolved, so one directory spelled two ways is one root."""
    return {Path(path).resolve() for path in paths}


# ---------------------------------------------------------------------------
# The switch at sync: a Mac connected before the shared server moves to it
# ---------------------------------------------------------------------------


class _Connected(NamedTuple):
    """A stdio entry the switch may move: the job it becomes, and the entry as read."""

    anchor: Path
    roots: list[Path]
    command: str
    args: list[str]
    env: dict[str, str]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Retry:
    """Where a failed move is remembered, beside the lock, and what it is read against."""

    record: Path
    engine_version: str
    now: Callable[[], datetime.datetime]


@dataclass(frozen=True, slots=True, kw_only=True)
class _Machine:
    """What one switch acts through: Claude Code's CLI, launchd, the answer, the job's home."""

    claude: Claude
    launchctl: launchd.Launchctl
    answer: AnswerCheck
    sleep: Callable[[float], None]
    home: Path | None
    label: str
    port: int


def switch_code(  # noqa: PLR0913 — the seams are the signature: version, clock, platform, CLI, launchd, answer, sleep, job, lock
    root: Path,
    *,
    engine_version: str,
    now: Callable[[], datetime.datetime],
    platform: str | None = None,
    claude: Claude = _claude,
    launchctl: launchd.Launchctl = launchd.run_launchctl,
    answer: AnswerCheck = launchd.await_answer,
    sleep: Callable[[float], None] = time.sleep,
    home: Path | None = None,
    label: str = launchd.LABEL,
    port: int = launchd.PORT,
    lock: Path | None = None,
) -> Switch | None:
    """Move this machine's Claude Code onto the shared server, or keep it there.

    Acts only on macOS with Claude Code installed, and only on an entry that
    is the switch's own: the stdio launcher connect writes, run through an
    instance's ``bin/dex`` and serving the instance at ``root``, which it
    moves; or, once moved, the shared server's URL, whose job it keeps
    loaded. Anything else is someone else's, and left alone unremarked.

    A move that fails, crashes included, is not tried again for a day on the
    same engine release, and says nothing while it waits: its issue was
    filed when it failed.

    Args:
        root: The instance syncing.
        engine_version: The running engine's version, which a failed move
            is remembered against.
        now: The UTC clock a failed move is timed by.
        platform: The ``sys.platform`` to act as; ``None`` reads the real one.
        claude: Runs ``claude mcp``.
        launchctl: Runs ``launchctl``.
        answer: Waits for the shared server to answer.
        sleep: Waits between looks at launchd, and at Claude Code's config.
        home: The home the job's plist, its log and the lock go under;
            ``None`` is the real one.
        label: The launchd job's label.
        port: The loopback port the shared server answers on.
        lock: The file the switch locks; ``None`` is the one under ``home``.

    Returns:
        What it did, or ``None`` when it had nothing to do, or another sync
        was already doing it.
    """
    machine = _Machine(
        claude=claude,
        launchctl=launchctl,
        answer=answer,
        sleep=sleep,
        home=home,
        label=label,
        port=port,
    )
    lock = lock if lock is not None else _home(home) / _SWITCH_LOCK
    retry = _Retry(record=lock.with_suffix(".failed"), engine_version=engine_version, now=now)
    try:
        return _switch(
            root,
            platform=sys.platform if platform is None else platform,
            machine=machine,
            lock=lock,
            retry=retry,
        )
    except Exception as e:  # noqa: BLE001 — the switch's broad catch, beside the pipeline's in run.py
        # A sync that raised here would leave its instance on the old release
        # with nobody watching, so whatever the switch hits becomes a failure
        # the sync reports and files, and the sync completes.
        return Switch(SwitchResult.FAILED, SwitchFailure.CRASHED, type(e).__name__)


def _switch(
    root: Path, *, platform: str, machine: _Machine, lock: Path, retry: _Retry
) -> Switch | None:
    """Pick the switch's work from Claude Code's entry, and do it under the lock."""
    if platform != "darwin" or absence("code") is not None:
        return None
    entry = _entry(code_config_path())
    if _is_shared(entry, machine.port):
        return _locked(lock, lambda: _keep(machine))
    if _connected(entry, root, release=retry.engine_version) is None:
        return None
    return _locked(lock, lambda: _move_if_connected(root, machine, retry))


def _move_if_connected(root: Path, machine: _Machine, retry: _Retry) -> Switch | None:
    """Move the entry as it reads now, unless a move on this release failed within the day.

    The entry is read again because another instance's sync may just have
    moved it.
    """
    connected = _connected(_entry(code_config_path()), root, release=retry.engine_version)
    if connected is None or _failed_recently(retry):
        return None
    switched = False
    try:
        outcome = _move(connected, machine)
        switched = outcome.result is SwitchResult.SWITCHED
    finally:
        # A crash is remembered as a failure too: it would only happen again.
        _remember(retry, switched=switched)
    return outcome


def _failed_recently(retry: _Retry) -> bool:
    """Did a move on this engine release fail less than a day ago?

    A record from another release is no reason to wait, since a newer one
    may carry the fix, and neither is one dated in the future, which only a
    clock set back could write.
    """
    try:
        raw = json.loads(retry.record.read_text(encoding="utf-8"))
        engine = raw["engine"]
        age = retry.now() - datetime.datetime.fromisoformat(raw["at"])
    except (OSError, ValueError, KeyError, TypeError):
        # No record, or one this cannot read: either way, nothing to wait out.
        return False
    return engine == retry.engine_version and datetime.timedelta(0) <= age < _SWITCH_RETRY


def _remember(retry: _Retry, *, switched: bool) -> None:
    """Record a failed move, or forget the last one once a move has worked.

    A record that cannot be written costs only the next sync's attempt, so
    its failure is not the switch's.
    """
    with contextlib.suppress(OSError):
        if switched:
            retry.record.unlink(missing_ok=True)
        else:
            stamp = {"engine": retry.engine_version, "at": retry.now().isoformat()}
            write_text(retry.record, json.dumps(stamp) + "\n")


def _home(home: Path | None) -> Path:
    return Path.home() if home is None else home


def _locked(path: Path, work: Callable[[], Switch | None]) -> Switch | None:
    """Do ``work`` holding the switch's lock; while another sync holds it, nothing."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        return work()


def _connected(entry: object, root: Path, *, release: str) -> _Connected | None:
    """The stdio entry connect wrote, serving ``root``, as the job it becomes; else ``None``.

    Its launcher must be an instance's own ``bin/dex`` and every root it
    serves an instance, checked as connect checks them: an entry the shared
    server could not serve either is not one this moves.

    And the anchor must be pinned to ``release``, the release this sync
    runs. The job runs the anchor's shim, so before the anchor's own sync
    moves its pin, the job would start the anchor's older release, which may
    have no shared server to answer with. Instances sync on their own
    schedules, so one that reaches a release before its anchor leaves the
    move to the anchor's sync.
    """
    launcher = _launcher(entry)
    if launcher is None:
        return None
    command, args, env = launcher
    shim = Path(command)
    if not shim.is_absolute() or shim != _shim(shim.parent.parent):
        return None
    try:
        anchor = _anchor_root(shim.parent.parent)
        roots = _instance_roots([Path(value) for value in _instance_flags(args)])
    except ValueError:
        return None
    if root.resolve() not in roots or not pins_release(anchor, release):
        return None
    return _Connected(anchor, roots, command, args, env)


def _launcher(entry: object) -> tuple[str, list[str], dict[str, str]] | None:
    """A stdio entry's command, arguments and environment, or ``None`` for any other shape.

    Claude Code files a stdio entry with an explicit type and an empty
    environment; an entry with neither is read as one too, as Claude Code
    reads it.
    """
    if not isinstance(entry, dict) or entry.get("type", "stdio") != "stdio":
        return None
    command, args, env = entry.get("command"), entry.get("args", []), entry.get("env", {})
    if not isinstance(command, str) or not _strings(args) or not _string_map(env):
        return None
    return command, list(args), dict(env)


def _strings(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _string_map(value: object) -> bool:
    return isinstance(value, Mapping) and all(
        isinstance(key, str) and isinstance(item, str) for key, item in value.items()
    )


def _move(connected: _Connected, machine: _Machine) -> Switch:
    """Install the job, wait for its answer, and only then rewrite Claude Code's entry.

    A job that will not load or answer is taken away again, and the stdio
    entry, not yet touched, stands.
    """
    address = launchd.url(machine.port)
    steps: tuple[tuple[SwitchFailure, Callable[[], object]], ...] = (
        (
            SwitchFailure.JOB_LOAD_FAILED,
            lambda: launchd.install(
                connected.anchor,
                connected.roots,
                path=_path(),
                label=machine.label,
                port=machine.port,
                home=machine.home,
                launchctl=machine.launchctl,
                sleep=machine.sleep,
            ),
        ),
        (SwitchFailure.NO_ANSWER, lambda: machine.answer(address, home=machine.home)),
    )
    for reason, step in steps:
        try:
            step()
        except (OSError, ValueError):
            return _abandon(reason, machine)
    return _rewrite(connected, address, machine)


def _rewrite(connected: _Connected, address: str, machine: _Machine) -> Switch:
    """Replace the stdio entry with the shared server's, and say where that left Claude Code.

    Unlike connect's clearing remove, this one must succeed: the entry was
    just read, so a refusal is a failure.
    """
    try:
        machine.claude("remove", "-s", "user", SERVER)
        machine.claude("add", "-s", "user", *_http(address))
    except ValueError:
        return _after_refusal(connected, machine)
    return Switch(SwitchResult.SWITCHED)


def _after_refusal(connected: _Connected, machine: _Machine) -> Switch:
    """Act on the entry a refused rewrite left, never on what the CLI said.

    A CLI can refuse a write it made, so the entry is read rather than
    inferred. With none, the stdio entry goes back as it was read, since a
    machine must never be left with no dex. Then: the shared server's entry
    standing means the move landed; any other entry means it did not, and
    the job goes; and no entry at all, the put-back refused too, keeps the
    job loaded for a reconnect to find. A config that never reads says
    nothing about the entry, so the job stays loaded, and the next move
    finds it and completes.
    """
    servers = _settled_servers(machine.sleep)
    if servers is not None and SERVER not in servers:
        env = [flag for key, value in connected.env.items() for flag in ("-e", f"{key}={value}")]
        with contextlib.suppress(ValueError):
            machine.claude(
                "add", "-s", "user", SERVER, *env, "--", connected.command, *connected.args
            )
        servers = _settled_servers(machine.sleep)
    if servers is None:
        return Switch(SwitchResult.FAILED, SwitchFailure.ENTRY_REWRITE_FAILED)
    entry = servers.get(SERVER)
    if _is_shared(entry, machine.port):
        return Switch(SwitchResult.SWITCHED)
    if entry is None:
        return Switch(SwitchResult.FAILED, SwitchFailure.ENTRY_LOST)
    return _abandon(SwitchFailure.ENTRY_REWRITE_FAILED, machine)


def _settled_servers(sleep: Callable[[float], None]) -> dict[str, object] | None:
    """Claude Code's servers, read again while its config will not parse; ``None`` if it never does.

    Every running session rewrites that file, so one read can land mid-write.
    """
    config = code_config_path()
    for _ in range(_CONFIG_READS - 1):
        servers = _servers(config)
        if servers is not None:
            return servers
        sleep(_CONFIG_REREAD)
    return _servers(config)


def _abandon(reason: SwitchFailure, machine: _Machine) -> Switch:
    """Take the half-made job away again, and say why the switch stopped.

    A job that will not go, or cannot be seen to, keeps its plist and is
    left for the next sync's install to replace: the reason that stopped
    this one is the failure worth filing.
    """
    with contextlib.suppress(OSError, ValueError):
        launchd.uninstall(
            label=machine.label,
            home=machine.home,
            launchctl=machine.launchctl,
            sleep=machine.sleep,
        )
    return Switch(SwitchResult.FAILED, reason)


def _keep(machine: _Machine) -> Switch | None:
    """Keep a switched machine's job loaded; never take it away.

    A job whose plist or anchor is gone cannot be repaired unattended, so it
    is reported and the entry is left as it is.
    """
    job = launchd.read_job(label=machine.label, home=machine.home)
    if job is None:
        return Switch(SwitchResult.FAILED, SwitchFailure.JOB_MISSING)
    if not _shim(job.anchor).is_file():
        return Switch(SwitchResult.FAILED, SwitchFailure.ANCHOR_MISSING)
    # Loaded, or launchctl would not say: either way the server may be
    # answering sessions now, and a reload would drop them.
    if launchd.loaded(label=machine.label, launchctl=machine.launchctl) is not False:
        return None
    try:
        launchd.load(
            label=machine.label,
            home=machine.home,
            launchctl=machine.launchctl,
            sleep=machine.sleep,
        )
    except (OSError, ValueError):
        return Switch(SwitchResult.FAILED, SwitchFailure.RELOAD_FAILED)
    return Switch(SwitchResult.RELOADED)


def switch_issue(
    reason: SwitchFailure, *, error: str | None, engine_version: str
) -> issues.Filable:
    """The engine issue a failed switch files: the reason, and nothing from the machine.

    Every field is a fixed word, the engine's version or an exception's
    class name, so no path, CLI output or other text from the owner's
    machine has a way onto the public tracker.

    Args:
        reason: Why the switch failed.
        error: The exception's class name, when it crashed.
        engine_version: The running engine's version.
    """
    key = f"{_SWITCH_ISSUE}|{reason}"
    fp = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]  # noqa: S324 — dedup key, not a security context

    def body(regression_of: int | None) -> str:
        lines = [
            "Automated report from a dex sync: moving this machine's Claude Code to the",
            "shared dex server failed. Fixed fields only — nothing from the machine is sent.",
            "",
        ]
        if regression_of is not None:
            lines += [
                f"Recurrence of #{regression_of} on a newer engine — possible regression.",
                "",
            ]
        lines += [f"- engine: {engine_version}", f"- reason: {reason}"]
        if error is not None:
            lines.append(f"- error: {error}")
        return "\n".join(lines)

    return issues.Filable(
        fingerprint=fp,
        title=f"[auto] sync: the shared dex server switch failed: {reason} fp-{fp}",
        summary=f"the shared dex server switch failed ({reason})",
        body=body,
    )


def _instance_roots(paths: Sequence[Path]) -> list[Path]:
    """The roots to serve, validated exactly as the server validates them.

    The same :func:`~dex_engine.serve.roster.build_roster` the server runs at
    startup, so a roster the app could not serve is refused here — in front of
    someone reading the output — rather than at a launch nobody watches.

    Raises:
        ValueError: A path is not an instance root, or two share a basename.
    """
    return [instance.root for instance in build_roster(paths).instances.values()]


def _anchor_root(path: Path) -> Path:
    """The anchor instance, resolved, with the shim the client will execute.

    An instance like any other, plus the one file the clients actually run: a
    config naming a command that is not there fails inside a process that
    reports nothing back.

    Raises:
        ValueError: Not an instance root, or it carries no shim.
    """
    (root,) = _instance_roots([path])
    if not _shim(root).is_file():
        raise ValueError(
            f"{path}: no bin/dex to launch — the anchor is the instance whose shim runs "
            "the server, and `bin/dex sync` is what writes one"
        )
    return root


def build_parser() -> argparse.ArgumentParser:
    """The argparse tree: dex-connect --instance PATH [--client C] [--anchor/--config PATH]."""
    parser = argparse.ArgumentParser(
        prog="dex-connect",
        description="Merge a 'dex' MCP server entry into this machine's chat clients "
        "so their sessions can search, read and capture into these instances.",
    )
    parser.add_argument(
        "--instance",
        dest="instances",
        action="append",
        required=True,
        metavar="PATH",
        type=Path,
        help="an instance root to serve; repeat for each one (re-running with a "
        "different list is how the served set changes)",
    )
    parser.add_argument(
        "--client",
        dest="clients",
        action="append",
        choices=CLIENTS,
        help="a client to write; repeat for each one (default: every client found "
        "on this machine). 'desktop' is the Claude desktop app's chat, 'code' is "
        "Claude Code at user scope",
    )
    parser.add_argument(
        "--anchor",
        metavar="PATH",
        type=Path,
        help="the instance whose bin/dex launches the server, and whose engine pin "
        "therefore governs it (default: the first --instance)",
    )
    parser.add_argument(
        "--config",
        metavar="PATH",
        type=Path,
        help="the desktop app's config file to merge into (default: its location on macOS)",
    )
    return parser


def _write(client: str, *, anchor: Path, roots: Sequence[Path], config: Path | None) -> str:
    """One client's write, dispatched."""
    if client == "code":
        return connect_code(anchor=anchor, roots=roots)
    return connect(
        config if config is not None else default_config_path(),
        anchor=anchor,
        roots=roots,
        path=_path(),
    )


def main(argv: list[str] | None = None) -> None:
    """Parse, validate the roster and the anchor, write each client, print the summary.

    Each client is written on its own: one that fails is named on stderr
    with its reason and the run exits non-zero, while what the others wrote
    stands and their lines still print, since each says what to do next.
    """
    args = build_parser().parse_args(argv)
    # Named clients are written or explained; unnamed means whatever is here.
    asked = tuple(dict.fromkeys(args.clients)) if args.clients else CLIENTS
    try:
        anchor = _anchor_root(args.anchor or args.instances[0])
        roots = _instance_roots(args.instances)
    except (OSError, ValueError) as e:
        sys.exit(f"dex-connect: {e}")
    written: list[str] = []
    skipped: list[str] = []
    failed: list[str] = []
    for client in asked:
        missing = absence(client, config=args.config)
        if missing is not None:
            skipped.append(f"{client}: skipped — {missing}")
            continue
        try:
            written.append(_write(client, anchor=anchor, roots=roots, config=args.config))
        except (OSError, ValueError) as e:
            failed.append(f"dex-connect: {_NAMES[client]}: failed — {e}")
    if not written and not failed:
        # A run that reached no client wrote nothing, and a zero exit on
        # nothing is how an owner ends up believing they are connected.
        sys.exit("dex-connect: nothing was written — " + "; ".join(skipped))
    sys.stdout.write("".join(f"{line}\n" for line in written + skipped))
    if failed:
        # Where both streams land in one place, the lines come before the failures.
        sys.stdout.flush()
        sys.exit("\n".join(failed))


if __name__ == "__main__":
    main()
