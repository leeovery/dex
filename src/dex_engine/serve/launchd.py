"""The launchd job that runs one shared dex server for every Claude Code session.

The one place that knows the job: its label, its port, where its plist and log
live, how it is loaded and unloaded, how to tell the server behind it answers,
and how to read back what it serves.

launchd owns the listening socket, not the server: the job declares a
``Listeners`` socket on loopback, launchd binds it at load, and the first
connection starts the server, which takes the socket over. So the job has no
``RunAtLoad`` and no ``KeepAlive`` — nothing runs until a session asks, and a
server that exits leaves the port with launchd, ready to start the next one.

The job runs the anchor instance's own ``bin/dex``, never a command naming a
release: the anchor's pin stays the one version authority, and the job's
arguments are the served list, as a stdio entry's are.

Every function takes the label, port and home it acts on, defaulting to the
real ones, so a rehearsal can load a throwaway job beside the real one; and
every ``launchctl`` call goes through one :data:`Launchctl` runner, so tests
never reach launchd at all.
"""

import contextlib
import http.client
import itertools
import json
import os
import plistlib
import signal
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NamedTuple
from xml.parsers.expat import ExpatError

from mcp.types import LATEST_PROTOCOL_VERSION

from dex_engine.atomic import write_bytes
from dex_engine.version import engine_version

__all__ = [
    "ANSWER_WAIT",
    "LABEL",
    "LAUNCHCTL_TIMEOUT",
    "PORT",
    "Launchctl",
    "Served",
    "await_answer",
    "install",
    "load",
    "loaded",
    "log_path",
    "plist_path",
    "read_job",
    "render",
    "restore",
    "run_launchctl",
    "saved",
    "uninstall",
    "url",
]

LABEL = "com.github.leeovery.dex.serve"

# Below macOS's ephemeral range (49152 up), so an outgoing connection is never
# handed it while launchd is not holding it.
PORT = 47811

# Seconds one launchctl call may take before it counts as having failed.
LAUNCHCTL_TIMEOUT = 30.0

# The first connection makes launchd start the server, and uvx may still be
# building the anchor's release environment behind it.
ANSWER_WAIT = 60.0

# The socket name the server asks launchd for when it takes the port over.
_SOCKET = "Listeners"
_HOST = "127.0.0.1"
_AGENTS = Path("Library/LaunchAgents")
_LOG = Path("Library/Logs/dex-serve.log")
# The name the dex server gives itself in its initialize answer.
_SERVER_NAME = "dex"
_RETRY_EVERY = 0.5
_UNLOAD_POLL = 0.1
_UNLOAD_WAIT = 10.0
_UNLOAD_POLLS = int(_UNLOAD_WAIT / _UNLOAD_POLL)

# Runs ``launchctl`` with these arguments and returns how it ended.
Launchctl = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def run_launchctl(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """The real :data:`Launchctl`: ``/bin/launchctl``, its output captured.

    A call that runs past :data:`LAUNCHCTL_TIMEOUT` is killed, and ends as
    a killed process does, with a negative status: a failure to whatever
    checks for success, and no answer to :func:`loaded`. A hung launchctl
    cannot hang the unattended sync that called it.
    """
    argv = ["/bin/launchctl", *args]
    try:
        # No shell, and every argument is a label, a domain or a path built here.
        return subprocess.run(  # noqa: S603
            argv, capture_output=True, text=True, check=False, timeout=LAUNCHCTL_TIMEOUT
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(
            argv, -signal.SIGKILL, "", f"no answer in {LAUNCHCTL_TIMEOUT:g} seconds"
        )


class Served(NamedTuple):
    """What a job runs: the anchor whose shim launches it, and the roots it serves."""

    anchor: Path
    roots: tuple[Path, ...]


def url(port: int = PORT) -> str:
    """Where the shared server answers MCP."""
    return f"http://{_HOST}:{port}/mcp"


def plist_path(label: str = LABEL, home: Path | None = None) -> Path:
    """The job's plist, under the user's LaunchAgents."""
    return _home(home) / _AGENTS / f"{label}.plist"


def log_path(home: Path | None = None) -> Path:
    """Where the server's stdout and stderr go."""
    return _home(home) / _LOG


def render(  # noqa: PLR0913 — the job is its parameters: anchor, roots, PATH, label, port, home
    anchor: Path,
    roots: Sequence[Path],
    *,
    path: str,
    label: str = LABEL,
    port: int = PORT,
    home: Path | None = None,
) -> bytes:
    """The job's plist, as bytes.

    Args:
        anchor: The instance whose ``bin/dex`` the job runs, absolute.
        roots: The instance roots to serve, absolute, in order.
        path: The PATH the server runs with. launchd's own holds no Homebrew,
            so ``uvx`` inside the shim would not resolve without it.
        label: The job's label.
        port: The loopback port launchd listens on for it.
        home: The user's home; ``None`` is the real one.
    """
    log = str(log_path(home))
    job = {
        "Label": label,
        "ProgramArguments": _program(anchor, roots),
        "Sockets": {
            _SOCKET: {
                "SockNodeName": _HOST,
                "SockServiceName": str(port),
                "SockType": "stream",
            }
        },
        "EnvironmentVariables": {"PATH": path},
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    return plistlib.dumps(job)


def install(  # noqa: PLR0913 — the seams are the signature: label, port, home, launchctl, sleep
    anchor: Path,
    roots: Sequence[Path],
    *,
    path: str,
    label: str = LABEL,
    port: int = PORT,
    home: Path | None = None,
    launchctl: Launchctl = run_launchctl,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Write the job's plist and load it, replacing any copy already loaded.

    A job already loaded from exactly this plist is left running: reloading
    it would only restart a server that is answering sessions now. Take
    :func:`saved` first to be able to :func:`restore` what was there if this
    fails, or if the server it loads does not answer.

    Raises:
        ValueError: launchd would not unload the old job or load the new one;
            its own words are the detail.
        OSError: The plist or the log's folder could not be written.
    """
    job = render(anchor, roots, path=path, label=label, port=port, home=home)
    # A job launchctl would not report on is left as loaded too: the answer
    # check that follows an install says whether it serves.
    if saved(label, home) == job and loaded(label=label, launchctl=launchctl) is not False:
        return
    plist = plist_path(label, home)
    plist.parent.mkdir(parents=True, exist_ok=True)
    # launchd opens the log itself and creates no folder to put it in.
    log_path(home).parent.mkdir(parents=True, exist_ok=True)
    write_bytes(plist, job)
    _load(plist, label, launchctl, sleep)


def saved(label: str = LABEL, home: Path | None = None) -> bytes | None:
    """The job's plist as it stands, or ``None`` when there is none."""
    try:
        return plist_path(label, home).read_bytes()
    except (FileNotFoundError, NotADirectoryError):
        return None


def restore(
    previous: bytes | None,
    *,
    label: str = LABEL,
    home: Path | None = None,
    launchctl: Launchctl = run_launchctl,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Put back the job :func:`saved` read, loaded; with none, leave no job at all.

    Raises:
        ValueError: launchd would not unload the job there now or load the
            one put back.
        OSError: The plist could not be written.
    """
    if previous is None:
        uninstall(label=label, home=home, launchctl=launchctl, sleep=sleep)
        return
    plist = plist_path(label, home)
    write_bytes(plist, previous)
    _load(plist, label, launchctl, sleep)


def uninstall(
    *,
    label: str = LABEL,
    home: Path | None = None,
    launchctl: Launchctl = run_launchctl,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Unload the job if it is loaded, and delete its plist if there is one.

    The plist goes only once launchd has let the job go: deleting it from
    under a job launchd still holds leaves a job nothing can name again.

    Raises:
        ValueError: launchd still held the job when the wait ran out, or
            launchctl would not say whether it did; the plist is left.
    """
    _unload(label, launchctl, sleep)
    # A file where a folder on the path should be is a plist that is not
    # there, which is the state wanted.
    with contextlib.suppress(FileNotFoundError, NotADirectoryError):
        plist_path(label, home).unlink()


def load(
    *,
    label: str = LABEL,
    home: Path | None = None,
    launchctl: Launchctl = run_launchctl,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Load the job from its plist as it stands, unloading any copy first.

    Raises:
        ValueError: launchd would not unload the old copy or load this one.
    """
    _load(plist_path(label, home), label, launchctl, sleep)


def loaded(*, label: str = LABEL, launchctl: Launchctl = run_launchctl) -> bool | None:
    """Is the job loaded into this user's GUI domain? ``None`` when launchctl would not say.

    A ``print`` killed before it finished said nothing either way, and
    reading that as "not loaded" would boot out a server answering sessions
    now, or delete the plist of a job launchd still holds.
    """
    status = launchctl(["print", _service(label)]).returncode
    if status < 0:
        return None
    return status == 0


def read_job(*, label: str = LABEL, home: Path | None = None) -> Served | None:
    """The anchor and roots the job's plist runs, or ``None`` if it can't be read.

    The plist is read back as :func:`render` writes it. Anything else — no
    file, not a plist, no ``--anchor`` — is no job this can name.
    """
    try:
        with plist_path(label, home).open("rb") as f:
            job = plistlib.load(f)
    except (OSError, ValueError, ExpatError):
        return None
    argv = job.get("ProgramArguments") if isinstance(job, dict) else None
    if not isinstance(argv, list) or not all(isinstance(arg, str) for arg in argv):
        return None
    pairs = list(itertools.pairwise(argv))
    anchor = next((value for flag, value in pairs if flag == "--anchor"), None)
    if anchor is None:
        return None
    roots = tuple(Path(value) for flag, value in pairs if flag == "--instance")
    return Served(Path(anchor), roots)


def await_answer(
    address: str,
    *,
    timeout: float = ANSWER_WAIT,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    home: Path | None = None,
) -> None:
    """Wait for the dex server to answer an MCP ``initialize`` at ``address``.

    A connection that fails is tried again until ``timeout`` runs out: the
    server may not be up yet. An answer that is not dex's is final, since
    waiting will not change what is on the port.

    Args:
        address: The MCP endpoint, :func:`url`.
        timeout: Seconds to wait in all.
        clock: Monotonic seconds, read for the deadline.
        sleep: Waits between attempts.
        home: The home the job was installed under, whose log a failure names;
            ``None`` is the real one.

    Raises:
        ValueError: No answer before the deadline, or an answer that is not
            the dex server's.
    """
    deadline = clock() + timeout
    while True:
        try:
            status, body = _initialize(address, timeout=max(deadline - clock(), _RETRY_EVERY))
        except urllib.error.HTTPError as e:
            raise ValueError(f"{address} answered HTTP {e.code}, not the dex server") from None
        # Before HTTPException: a connection dropped before any status line
        # (RemoteDisconnected) is both, and it is a server not up yet.
        except OSError as e:
            if clock() + _RETRY_EVERY >= deadline:
                raise ValueError(
                    f"no answer at {address} within {timeout:g} seconds ({_reason(e)}) — "
                    f"the server's log is {log_path(home)}"
                ) from None
            sleep(_RETRY_EVERY)
            continue
        except http.client.HTTPException:
            raise ValueError(f"{address} answered, but not as the dex server") from None
        _check(address, status, body)
        return


def _load(plist: Path, label: str, launchctl: Launchctl, sleep: Callable[[float], None]) -> None:
    """Unload whatever runs under ``label``, then load ``plist`` in its place.

    Raises:
        ValueError: The old job outlived the wait or could not be seen to go,
            or launchd refused the new one.
    """
    _unload(label, launchctl, sleep)
    done = launchctl(["bootstrap", _domain(), str(plist)])
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip() or f"exit {done.returncode}"
        raise ValueError(f"launchd would not load {plist}: {detail}")


def _unload(label: str, launchctl: Launchctl, sleep: Callable[[float], None]) -> None:
    """Boot the job out and wait until launchd lets it go.

    ``bootout`` returns once it has signalled the server, not once the server
    has exited, and launchd refuses to load the label again until it has: a
    running server takes about a second to stop. Its own failure is ignored,
    since a job that was never loaded is the usual case on a first install.

    Raises:
        ValueError: launchd still held the job when the wait ran out, or a
            look at it went unanswered, which alone outlasts the whole wait.
    """
    launchctl(["bootout", _service(label)])
    for _ in range(_UNLOAD_POLLS):
        state = loaded(label=label, launchctl=launchctl)
        if state is None:
            raise ValueError(f"launchctl would not say whether {label} was still loaded")
        if not state:
            return
        sleep(_UNLOAD_POLL)
    raise ValueError(f"launchd still held {label} {_UNLOAD_WAIT:g} seconds after unloading it")


def _program(anchor: Path, roots: Sequence[Path]) -> list[str]:
    """What launchd runs: the anchor's shim, in launchd mode, serving every root."""
    argv = [str(anchor / "bin" / "dex"), "serve", "--launchd", "--anchor", str(anchor)]
    for root in roots:
        argv += ["--instance", str(root)]
    return argv


def _home(home: Path | None) -> Path:
    return Path.home() if home is None else home


def _domain() -> str:
    """This user's GUI domain, where a LaunchAgent loads."""
    return f"gui/{os.getuid()}"


def _service(label: str) -> str:
    return f"{_domain()}/{label}"


def _initialize(address: str, *, timeout: float) -> tuple[int, bytes]:
    """POST one MCP ``initialize`` and return the status and body."""
    message = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": LATEST_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "dex-connect", "version": engine_version()},
        },
    }
    request = urllib.request.Request(  # noqa: S310 — the URL is built here, always http on loopback
        address,
        data=json.dumps(message).encode("utf-8"),
        headers={
            "content-type": "application/json",
            "accept": "application/json, text/event-stream",
        },
        method="POST",
    )
    # No proxy: urllib otherwise sends even a loopback request through the
    # environment's or the system's, which never reaches this machine's port.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        return response.status, response.read()


def _check(address: str, status: int, body: bytes) -> None:
    """Refuse an answer that is not a successful initialize from the dex server."""
    if status != 200:  # noqa: PLR2004 — the one status an initialize answers with
        raise ValueError(f"{address} answered HTTP {status}, not the dex server")
    name = None
    with contextlib.suppress(ValueError):
        name = _server_name(json.loads(body))
    if name != _SERVER_NAME:
        raise ValueError(f"{address} answered, but not as the dex server")


def _server_name(answer: object) -> object:
    """The ``serverInfo.name`` of a JSON-RPC initialize result, or ``None``."""
    result = answer.get("result") if isinstance(answer, dict) else None
    info = result.get("serverInfo") if isinstance(result, dict) else None
    return info.get("name") if isinstance(info, dict) else None


def _reason(error: OSError) -> str:
    """What a failed connection says, without urllib's wrapper around it."""
    if isinstance(error, urllib.error.URLError):
        return str(error.reason)
    return str(error) or type(error).__name__
