"""dex-serve's launchd mode: the same server, over HTTP, on a socket launchd holds.

launchd keeps the job's port and starts the process on the first connection
to it. The process serves MCP's streamable HTTP there, stateless, until
nothing has been open for a spell or the anchor instance's pin moves, then
exits; launchd starts it again on the next connection, at whatever release
the anchor's pin names by then.

Idle means nothing open, not nothing arriving: a Claude Code session holds a
``subscriptions/listen`` request open for as long as it lives, and reopens it
within about two seconds of the server going away. A server that counted
only arrivals would restart every spell under each open session; one whose
exit waited on open requests would hold off launchd's restart for minutes.
"""

import asyncio
import contextlib
import ctypes
import datetime
import logging
import os
import signal
import socket
import sys
import time
from collections.abc import Callable, Coroutine, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any, TypeAlias

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from dex_engine.pin import pin_fields, pin_written

__all__ = ["IDLE", "PIN_INTERVAL", "Activity", "launchd_socket", "serve"]

IDLE = 15 * 60.0
PIN_INTERVAL = 60.0
# The seconds an exit gives open requests before cancelling them. uvicorn's
# default waits on them for as long as they stay open, and launchd starts no
# replacement while the old process lives.
_GRACE = 1
# How recently a pin naming another release must have been written for the
# process to read it as a sync that ran while it launched.
_RACE = 60.0
# The name the job's plist gives its socket.
_LISTENERS = b"Listeners"
# uvicorn's own line when an exit's grace runs out with requests still open.
_GRACE_EXCEEDED = "Cancel %s running task(s), timeout graceful shutdown exceeded"


def launchd_socket() -> socket.socket:
    """The listening socket launchd holds for this job.

    Raises:
        OSError: launchd handed over no socket: the process is not running
            as a launchd job, or the job declares no ``Listeners`` socket.
    """
    libsystem = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    fds = ctypes.POINTER(ctypes.c_int)()
    count = ctypes.c_size_t()
    error = libsystem.launch_activate_socket(_LISTENERS, ctypes.byref(fds), ctypes.byref(count))
    if error:
        raise OSError(
            error,
            f"launch_activate_socket({_LISTENERS.decode()}): {os.strerror(error)} — "
            "--launchd serves only as a launchd job whose plist declares that socket",
        )
    fd = fds[0]
    libsystem.free(fds)
    return socket.socket(fileno=fd)


class Activity:
    """An ASGI layer that knows whether any request is open, and since when none has been."""

    def __init__(self, app: ASGIApp, clock: Callable[[], float] = time.monotonic) -> None:
        """Wrap ``app``; ``clock`` is a monotonic clock in seconds, and it starts the quiet."""
        self._app = app
        self._clock = clock
        self._open = 0
        self._since = clock()

    # Kept out of mutmut's reach: uvicorn tells an app from an app factory by
    # calling it with no arguments, and mutmut's trampoline takes any
    # arguments, so under it this layer reads as a factory and every served
    # test fails before a single mutant runs.
    async def __call__(
        self, scope: Scope, receive: Receive, send: Send
    ) -> None:  # pragma: no mutate block
        """Pass the call to the app, counting it while it lasts when it is an HTTP request."""
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        self._count(1)
        try:
            await self._app(scope, receive, send)
        finally:
            self._count(-1)

    def quiet_for(self) -> float | None:
        """Seconds since a request last started or ended; ``None`` while one is open."""
        return None if self._open else self._clock() - self._since

    def _count(self, change: int) -> None:
        self._open += change
        self._since = self._clock()


def _stderr(line: str) -> None:
    """One line to launchd's log, stamped: the file holds every process's lines."""
    stamp = datetime.datetime.now(tz=datetime.UTC).astimezone().isoformat(timespec="seconds")
    sys.stderr.write(f"{stamp} dex-serve: {line}\n")
    sys.stderr.flush()


def serve(  # noqa: PLR0913 — the socket, the clock and the log are seams, the spans are what tests shorten
    server: MCPServer,
    sock: socket.socket,
    *,
    anchor: Path,
    served: Sequence[str],
    idle: float = IDLE,
    pin_interval: float = PIN_INTERVAL,
    log: Callable[[str], None] = _stderr,
    now: Callable[[], float] = time.time,
) -> None:
    """Serve ``server`` on ``sock`` until it falls idle or the anchor's pin moves.

    Args:
        server: The built server, tools attached. Its version is the release
            this process runs, which the anchor's pin has to name.
        sock: A listening loopback socket. The port it is bound to is the
            one the host and origin checks admit.
        anchor: The instance whose pin names the release this process runs.
        served: The served instances' names, for the start line.
        idle: Seconds with no request open, started or ended before the
            process exits.
        pin_interval: Seconds between reads of the anchor's pin.
        log: Where the start line and the exit line go.
        now: The wall clock, in epoch seconds, that the pin's age is read against.
    """
    host, port = sock.getsockname()[:2]
    activity = Activity(_app(server, port))
    http = _Server(
        uvicorn.Config(
            activity,
            log_level="warning",
            access_log=False,
            timeout_graceful_shutdown=_GRACE,
            lifespan="on",
        ),
        log,
    )
    pinned = _read_pin(anchor)
    log(f"dex-serve {server.version} on {host}:{port}, serving {', '.join(served)}")
    if _pinned_as_it_launched(anchor, pinned, server.version, now=now, log=log):
        return
    watches = [_until_idle(activity, idle), _until_the_pin_moves(anchor, pinned, pin_interval)]
    with _quiet_logs():
        asyncio.run(_serve_until_stopped(http, sock, watches))


class _Server(uvicorn.Server):
    """uvicorn's server, saying once why it exits, at the moment the exit begins.

    Said then rather than once serving ends, because uvicorn re-raises a
    signal it caught after shutting down: a process launchd stops dies
    before anything after ``serve()`` runs.
    """

    def __init__(self, config: uvicorn.Config, log: Callable[[str], None]) -> None:
        super().__init__(config)
        self._log = log
        self._said = False

    def stop(self, reason: str) -> None:
        """Begin the exit, giving open requests the grace, and say why."""
        self._say(reason)
        self.should_exit = True

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        """Say which signal stopped the server, then let uvicorn handle it."""
        self._say(f"stopped by {signal.Signals(sig).name}")
        super().handle_exit(sig, frame)

    def _say(self, reason: str) -> None:
        if not self._said:
            self._said = True
            self._log(f"exiting: {reason}")


def _app(server: MCPServer, port: int) -> ASGIApp:
    """The stateless HTTP app, answering only to this port's loopback names.

    The host and origin checks are what keep a web page from reaching the
    server through DNS rebinding.
    """
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
    return server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=hosts,
            allowed_origins=[f"http://{host}" for host in hosts],
        ),
    )


async def _serve_until_stopped(
    http: _Server, sock: socket.socket, watches: Sequence[Coroutine[Any, Any, str]]
) -> None:
    """Serve until a watch returns or a signal comes, whichever is first."""

    async def stop_on(watch: Coroutine[Any, Any, str]) -> None:
        http.stop(await watch)

    async with asyncio.TaskGroup() as group:
        watching = [group.create_task(stop_on(watch)) for watch in watches]
        try:
            await http.serve(sockets=[sock])
        finally:
            for task in watching:
                task.cancel()


async def _until_idle(activity: Activity, idle: float) -> str:
    # Each sleep runs to the moment the server would fall idle, or rechecks a
    # spell later while a request is open, so the exit is never late.
    while (quiet := activity.quiet_for()) is None or quiet < idle:  # noqa: ASYNC110
        await asyncio.sleep(idle if quiet is None else idle - quiet)
    return f"idle, nothing open for {idle:g}s"


@dataclass(frozen=True, slots=True)
class _Unreadable:
    """A pin that is there and will not read: a value of its own, as no pin is."""

    reason: str


# What the watch compares: the pin's fields, empty when there is no pin.
_Pin: TypeAlias = tuple[str, ...] | _Unreadable


def _read_pin(anchor: Path) -> _Pin:
    try:
        return tuple(pin_fields(anchor))
    except (OSError, UnicodeDecodeError) as e:
        return _Unreadable(str(e))


def _pinned_as_it_launched(
    anchor: Path,
    pinned: _Pin,
    running: str,
    *,
    now: Callable[[], float],
    log: Callable[[str], None],
) -> bool:
    """Whether a sync moved the pin as this process launched, which then exits at once.

    The shim launched this process by the pin it read. A sync that wrote a
    new pin after that read and before this one leaves the process on the
    old release, and the pin never moves again to say so: a pin naming
    another release, written moments ago. One naming another release and
    written earlier is no race but a release whose version is not its tag,
    which exiting for would restart the server for ever, so it is said once
    and served. A pin gone or unreadable since it was read is being written
    now, so launchd's relaunch reads whatever it then names.
    """
    tag = pinned[0] if isinstance(pinned, tuple) and pinned else None
    if tag is None or tag.removeprefix("v") == running:
        return False
    other = f"the anchor's pin names {_shown(pinned)}, and this process runs {running}"
    written = pin_written(anchor)
    if written is None or now() - written <= _RACE:
        log(f"exiting: {other}")
        return True
    log(f"{other}: a release whose version is not its tag, served as it is")
    return False


async def _until_the_pin_moves(anchor: Path, pinned: _Pin, interval: float) -> str:
    current = pinned
    while current == pinned:
        await asyncio.sleep(interval)
        current = await asyncio.to_thread(_read_pin, anchor)
    return f"the anchor's pin moved from {_shown(pinned)} to {_shown(current)}"


def _shown(pin: _Pin) -> str:
    if isinstance(pin, _Unreadable):
        return f"an unreadable pin ({pin.reason})"
    return " ".join(pin) if pin else "no pin"


@contextlib.contextmanager
def _quiet_logs() -> Iterator[None]:
    """Keep the log to the start and exit lines, and to what someone must act on.

    The SDK logs at INFO, some of it once per request, and building the
    server set the root logger to pass that.
    """
    root = logging.getLogger()
    uvicorn_log = logging.getLogger("uvicorn.error")
    level = root.level
    cancellations = _ExitCancellations()
    root.setLevel(max(level, logging.WARNING))
    uvicorn_log.addFilter(cancellations)
    try:
        yield
    finally:
        uvicorn_log.removeFilter(cancellations)
        root.setLevel(level)


class _ExitCancellations(logging.Filter):
    """Drops what uvicorn says about the requests an exit cancels.

    Every exit with a session open cancels that session's listen once the
    grace runs out. That is how the exit is meant to work, so neither
    uvicorn's count of the cancelled requests nor each one's traceback is a
    fault for the log to carry. Only an exit cancels a request, so a
    cancellation's traceback is never anything else.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        """Pass every record but those two."""
        cancelled = record.exc_info is not None and isinstance(
            record.exc_info[1], asyncio.CancelledError
        )
        return not cancelled and record.msg != _GRACE_EXCEEDED
