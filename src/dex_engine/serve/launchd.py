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
    "PORT",
    "Launchctl",
    "Served",
    "await_answer",
    "install",
    "loaded",
    "log_path",
    "plist_path",
    "read_job",
    "render",
    "run_launchctl",
    "uninstall",
    "url",
]

LABEL = "com.github.leeovery.dex.serve"

# Below macOS's ephemeral range (49152 up), so an outgoing connection is never
# handed it while launchd is not holding it.
PORT = 47811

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

# Runs ``launchctl`` with these arguments and returns how it ended.
Launchctl = Callable[[Sequence[str]], subprocess.CompletedProcess[str]]


def run_launchctl(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """The real :data:`Launchctl`: ``/bin/launchctl``, its output captured."""
    # No shell, and every argument is a label, a domain or a path built here.
    return subprocess.run(  # noqa: S603
        ["/bin/launchctl", *args], capture_output=True, text=True, check=False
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


def install(  # noqa: PLR0913 — the seams are the signature: label, port, home, launchctl
    anchor: Path,
    roots: Sequence[Path],
    *,
    path: str,
    label: str = LABEL,
    port: int = PORT,
    home: Path | None = None,
    launchctl: Launchctl = run_launchctl,
) -> None:
    """Write the job's plist and load it, replacing any copy already loaded.

    Raises:
        ValueError: launchd refused to load it; its own words are the detail.
        OSError: The plist or the log's folder could not be written.
    """
    plist = plist_path(label, home)
    plist.parent.mkdir(parents=True, exist_ok=True)
    # launchd opens the log itself and creates no folder to put it in.
    log_path(home).parent.mkdir(parents=True, exist_ok=True)
    write_bytes(plist, render(anchor, roots, path=path, label=label, port=port, home=home))
    # Not loaded is the state wanted before the load, so this one's failure
    # is the usual case on a first install, not an error.
    launchctl(["bootout", _service(label)])
    done = launchctl(["bootstrap", _domain(), str(plist)])
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip() or f"exit {done.returncode}"
        raise ValueError(f"launchd would not load {plist}: {detail}")


def uninstall(
    *, label: str = LABEL, home: Path | None = None, launchctl: Launchctl = run_launchctl
) -> None:
    """Unload the job if it is loaded, and delete its plist if there is one."""
    launchctl(["bootout", _service(label)])
    # A file where a folder on the path should be is a plist that is not
    # there, which is the state wanted.
    with contextlib.suppress(FileNotFoundError, NotADirectoryError):
        plist_path(label, home).unlink()


def loaded(*, label: str = LABEL, launchctl: Launchctl = run_launchctl) -> bool:
    """Is the job loaded into this user's GUI domain?"""
    return launchctl(["print", _service(label)]).returncode == 0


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
        except http.client.HTTPException:
            raise ValueError(f"{address} answered, but not as the dex server") from None
        except OSError as e:
            if clock() + _RETRY_EVERY >= deadline:
                raise ValueError(
                    f"no answer at {address} within {timeout:g} seconds ({_reason(e)})"
                ) from None
            sleep(_RETRY_EVERY)
            continue
        _check(address, status, body)
        return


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
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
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
