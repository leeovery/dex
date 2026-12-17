"""Tests for serve/http.py: the launchd mode, served for real on a loopback socket.

Each server runs in a thread on a socket bound to port 0, the way launchd
hands one over, with the idle cut to a second and the anchor's pin read ten
times a second, so every exit the tests wait on is a real exit. Requests go
over the wire with ``http.client``, and a request held open is a POST whose
body never comes, which the server reads as open until the client goes.
"""

import asyncio
import http.client
import json
import logging
import os
import re
import select
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, MutableMapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from mcp.server.mcpserver import MCPServer

from dex_engine import atomic
from dex_engine.pin import PIN_FILE
from dex_engine.serve import launchd
from dex_engine.serve.http import (
    Activity,
    _ExitCancellations,
    _pinned_as_it_launched,
    _until_idle,
    serve,
)
from dex_engine.version import engine_version

from .conftest import BOOKS, COFFEE, TEMPLATE

VERSION = engine_version()
# A pin naming the release the tests run, as the shim's pin does for the process it launches.
PINNED = f"v{VERSION} abc\n"
IDLE = 1.0
PIN_INTERVAL = 0.1
# Long enough that idleness never ends a test that is about something else.
LONG_IDLE = 60.0
# The instant a test's pin is dated to, and the clock reads from.
WRITTEN = 1_800_000_000.0
# The bound on any wait for something that should already have happened.
SETTLE = 5.0
HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}


def set_pin(root: Path, line: str | bytes | None, *, written: float | None = None) -> None:
    """Write the anchor's pin as given, or take it away; ``written`` dates it.

    Written whole, as sync writes it: a watch reading between a truncation
    and the write would see no pin, and exit for that instead.
    """
    path = root / PIN_FILE
    if line is None:
        path.unlink(missing_ok=True)
        return
    atomic.write_bytes(path, line if isinstance(line, bytes) else line.encode())
    if written is not None:
        os.utime(path, (written, written))


@dataclass
class Log:
    """The lines a server logged, and a signal once the first one is in."""

    lines: list[str] = field(default_factory=list)
    started: threading.Event = field(default_factory=threading.Event)

    def __call__(self, line: str) -> None:
        self.lines.append(line)
        self.started.set()


@dataclass(frozen=True)
class Live:
    """A server serving in a thread."""

    port: int
    thread: threading.Thread
    log: Log

    def exited_within(self, seconds: float) -> bool:
        self.thread.join(seconds)
        return not self.thread.is_alive()


def post(port: int, body: Any, **headers: str) -> tuple[int, bytes]:
    """One POST to /mcp: its status and its body."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=SETTLE)
    try:
        connection.request("POST", "/mcp", body=json.dumps(body), headers=HEADERS | headers)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


@contextmanager
def running(
    server: MCPServer,
    anchor: Path,
    *,
    idle: float = IDLE,
    now: Callable[[], float] = time.time,
) -> Iterator[Live]:
    """Serve in a thread; yield once the server has read the anchor's pin."""
    sock = socket.create_server(("127.0.0.1", 0))
    log = Log()
    thread = threading.Thread(
        target=serve,
        args=(server, sock),
        kwargs={
            "anchor": anchor,
            "served": [COFFEE, BOOKS],
            "idle": idle,
            "pin_interval": PIN_INTERVAL,
            "log": log,
            "now": now,
        },
        daemon=True,
    )
    live = Live(port=sock.getsockname()[1], thread=thread, log=log)
    thread.start()
    try:
        assert log.started.wait(SETTLE)
        yield live
    finally:
        thread.join(SETTLE)
        sock.close()


@contextmanager
def held_open(port: int) -> Iterator[socket.socket]:
    """A POST whose body never comes, open until the server closes it."""
    connection = socket.create_connection(("127.0.0.1", port), timeout=SETTLE)
    head = HEADERS | {"Host": f"127.0.0.1:{port}", "Content-Length": "100"}
    lines = "".join(f"{name}: {value}\r\n" for name, value in head.items())
    connection.sendall(f"POST /mcp HTTP/1.1\r\n{lines}\r\n".encode())
    try:
        yield connection
    finally:
        connection.close()


def read_to_close(connection: socket.socket) -> None:
    """Read until the server closes the connection; a stall past the timeout raises."""
    while connection.recv(4096):
        pass


@pytest.fixture
def anchor(roots: list[Path]) -> Path:
    set_pin(roots[0], PINNED)
    return roots[0]


class TestServing:
    def test_an_initialize_post_answers(self, server, anchor):
        with running(server, anchor) as live:
            status, body = post(live.port, INITIALIZE)
        assert status == 200
        assert json.loads(body)["result"]["serverInfo"]["name"] == "dex"

    def test_the_localhost_name_is_answered_too(self, server, anchor):
        with running(server, anchor) as live:
            status, _ = post(live.port, INITIALIZE, Host=f"localhost:{live.port}")
        assert status == 200

    def test_a_foreign_host_is_refused(self, server, anchor):
        with running(server, anchor) as live:
            status, _ = post(live.port, INITIALIZE, Host=f"attacker.example:{live.port}")
        assert status == 421

    def test_another_port_on_loopback_is_a_foreign_host(self, server, anchor):
        with running(server, anchor) as live:
            status, _ = post(live.port, INITIALIZE, Host=f"127.0.0.1:{live.port + 1}")
        assert status == 421

    def test_the_answer_check_takes_it_for_the_dex_server(self, server, anchor):
        with running(server, anchor) as live:
            launchd.await_answer(f"http://127.0.0.1:{live.port}/mcp", timeout=SETTLE)

    def test_a_request_outside_any_session_answers(self, server, anchor):
        with running(server, anchor) as live:
            status, body = post(live.port, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert status == 200
        assert json.loads(body)["result"]["tools"]

    @pytest.mark.parametrize("name", ["127.0.0.1", "localhost"])
    def test_its_own_loopback_origin_is_answered(self, server, anchor, name):
        with running(server, anchor) as live:
            status, _ = post(live.port, INITIALIZE, Origin=f"http://{name}:{live.port}")
        assert status == 200

    def test_a_foreign_origin_is_refused(self, server, anchor):
        with running(server, anchor) as live:
            status, _ = post(live.port, INITIALIZE, Origin="http://attacker.example")
        assert status == 403

    def test_the_start_line_names_the_release_the_address_and_the_instances(self, server, anchor):
        with running(server, anchor) as live:
            pass
        assert live.log.lines[0] == (
            f"dex-serve {VERSION} on 127.0.0.1:{live.port}, serving {COFFEE}, {BOOKS}"
        )


class TestIdle:
    def test_with_nothing_open_it_exits_once_idle(self, server, anchor):
        began = time.monotonic()
        with running(server, anchor) as live:
            assert live.exited_within(IDLE + SETTLE)
        assert time.monotonic() - began >= IDLE
        assert live.log.lines[-1] == f"exiting: idle, nothing open for {IDLE:g}s"

    def test_serving_leaves_the_process_logging_as_it_found_it(self, server, anchor):
        root, uvicorn_log = logging.getLogger(), logging.getLogger("uvicorn.error")
        level, filters = root.level, list(uvicorn_log.filters)
        root.setLevel(logging.INFO)
        try:
            with running(server, anchor) as live:
                assert live.exited_within(IDLE + SETTLE)
            assert (root.level, uvicorn_log.filters) == (logging.INFO, filters)
        finally:
            root.setLevel(level)

    def test_a_request_starts_the_idle_over(self, server, anchor):
        with running(server, anchor) as live:
            time.sleep(IDLE * 0.3)
            asked = time.monotonic()
            post(live.port, INITIALIZE)
            assert live.exited_within(IDLE + SETTLE)
        assert time.monotonic() - asked >= IDLE

    def test_a_request_held_open_keeps_it_up_past_the_idle(self, server, anchor):
        with running(server, anchor) as live, held_open(live.port):
            up = not live.exited_within(IDLE * 3)
            set_pin(anchor, "v99.0.0 def\n")
        assert up

    def test_an_exit_closes_a_request_held_open_within_two_seconds(self, server, anchor):
        with running(server, anchor) as live, held_open(live.port) as connection:
            set_pin(anchor, "v99.0.0 def\n")
            moved = time.monotonic()
            read_to_close(connection)
            closed = time.monotonic() - moved
        assert closed < 2.0
        assert live.log.lines[-1].startswith("exiting: the anchor's pin moved")


class TestPinWatch:
    @pytest.mark.parametrize(
        ("before", "after", "said"),
        [
            pytest.param(PINNED, "v99.0.0 def\n", f"v{VERSION} abc to v99.0.0 def", id="moves on"),
            pytest.param(
                f"v{VERSION}\n", PINNED, f"v{VERSION} to v{VERSION} abc", id="gains a commit"
            ),
            pytest.param(None, PINNED, f"no pin to v{VERSION} abc", id="appears"),
            pytest.param(PINNED, None, f"v{VERSION} abc to no pin", id="vanishes"),
        ],
    )
    def test_any_change_to_the_pin_exits(self, server, anchor, before, after, said):
        set_pin(anchor, before)
        with running(server, anchor, idle=LONG_IDLE) as live:
            set_pin(anchor, after)
            assert live.exited_within(SETTLE)
        assert live.log.lines[-1] == f"exiting: the anchor's pin moved from {said}"

    def test_the_same_fields_written_differently_are_no_move(self, server, anchor):
        with running(server, anchor, idle=LONG_IDLE) as live:
            set_pin(anchor, f"  v{VERSION}\tabc\r\n")
            up = not live.exited_within(PIN_INTERVAL * 5)
            set_pin(anchor, "v99.0.0 def\n")
        assert up

    @pytest.mark.parametrize(
        "age", [pytest.param(1.0, id="just now"), pytest.param(60.0, id="a minute ago")]
    )
    def test_a_pin_naming_another_release_written_as_it_launched_exits_at_once(
        self, server, anchor, age
    ):
        set_pin(anchor, "v0.0.1 abc\n", written=WRITTEN)
        with running(server, anchor, idle=LONG_IDLE, now=lambda: WRITTEN + age) as live:
            assert live.exited_within(SETTLE)
        assert live.log.lines[1:] == [
            f"exiting: the anchor's pin names v0.0.1 abc, and this process runs {VERSION}"
        ]

    @pytest.mark.parametrize(
        "age",
        [pytest.param(61.0, id="just over a minute ago"), pytest.param(86400.0, id="a day ago")],
    )
    def test_an_older_pin_naming_another_release_is_said_and_served(self, server, anchor, age):
        set_pin(anchor, "v0.0.1 abc\n", written=WRITTEN)
        with running(server, anchor, idle=LONG_IDLE, now=lambda: WRITTEN + age) as live:
            up = not live.exited_within(PIN_INTERVAL * 5)
            said = live.log.lines[1:]
            set_pin(anchor, "v99.0.0 def\n")
        assert up
        assert said == [
            (
                f"the anchor's pin names v0.0.1 abc, and this process runs {VERSION}: "
                "a release whose version is not its tag, served as it is"
            )
        ]

    def test_a_pin_gone_since_it_was_read_is_being_written_now(self, anchor):
        set_pin(anchor, None)
        lines: list[str] = []
        exits = _pinned_as_it_launched(
            anchor, ("v0.0.1", "abc"), VERSION, now=lambda: WRITTEN + 86400, log=lines.append
        )
        assert exits
        assert lines == [
            f"exiting: the anchor's pin names v0.0.1 abc, and this process runs {VERSION}"
        ]

    def test_the_release_a_racing_pin_names_serves_when_relaunched(self, anchor):
        set_pin(anchor, "v0.0.1 abc\n", written=WRITTEN)
        relaunched = MCPServer("dex", version="0.0.1")
        with running(relaunched, anchor, idle=LONG_IDLE, now=lambda: WRITTEN + 1) as live:
            up = not live.exited_within(PIN_INTERVAL * 5)
            set_pin(anchor, "v99.0.0 def\n")
        assert up
        assert (
            live.log.lines[-1] == "exiting: the anchor's pin moved from v0.0.1 abc to v99.0.0 def"
        )

    @pytest.mark.parametrize(
        "line",
        [
            pytest.param(PINNED, id="its tag"),
            pytest.param(f"{VERSION} abc\n", id="its tag without the v"),
            pytest.param(None, id="no pin, as an unpinned anchor runs main"),
        ],
    )
    def test_a_pin_naming_the_running_release_keeps_it_serving(self, server, anchor, line):
        set_pin(anchor, line)
        with running(server, anchor, idle=LONG_IDLE) as live:
            up = not live.exited_within(PIN_INTERVAL * 5)
            set_pin(anchor, "v99.0.0 def\n")
        assert up

    def test_a_pin_that_turns_unreadable_exits(self, server, anchor):
        with running(server, anchor, idle=LONG_IDLE) as live:
            (anchor / PIN_FILE).chmod(0)
            assert live.exited_within(SETTLE)
        assert live.log.lines[-1].startswith(
            f"exiting: the anchor's pin moved from v{VERSION} abc to an unreadable pin ("
        )

    def test_a_pin_that_will_not_decode_is_unreadable(self, server, anchor):
        with running(server, anchor, idle=LONG_IDLE) as live:
            set_pin(anchor, b"\xff\xfe v1\n")
            assert live.exited_within(SETTLE)
        assert live.log.lines[-1].startswith(
            f"exiting: the anchor's pin moved from v{VERSION} abc to an unreadable pin ("
        )
        assert "can't decode byte 0xff" in live.log.lines[-1]

    def test_an_unreadable_pin_at_start_is_a_value_of_its_own(self, server, anchor):
        set_pin(anchor, b"\xff\xfe v1\n")
        with running(server, anchor, idle=LONG_IDLE) as live:
            up = not live.exited_within(PIN_INTERVAL * 5)
            set_pin(anchor, PINNED)
            assert live.exited_within(SETTLE)
        assert up
        assert live.log.lines[-1].startswith(
            "exiting: the anchor's pin moved from an unreadable pin ("
        )
        assert live.log.lines[-1].endswith(f") to v{VERSION} abc")


# The launchd job's own process, as near as a test gets: a fresh interpreter
# serving on a socket it inherits, logging where launchd would.
CHILD = """
import socket, sys
from pathlib import Path
from dex_engine.serve.http import serve
from dex_engine.serve.roster import build_roster
from dex_engine.serve.server import build_server

fd, root, template = int(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
server = build_server(build_roster([root]), template=template)
serve(server, socket.socket(fileno=fd), anchor=root, served=[root.name], pin_interval=0.1)
"""


@contextmanager
def launched(anchor: Path) -> Iterator[tuple[subprocess.Popen[str], int]]:
    """The server in a child process, on a socket it inherits; yield once it has answered."""
    sock = socket.create_server(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    child = subprocess.Popen(  # noqa: S603 — this interpreter, test-built args
        [sys.executable, "-c", CHILD, str(sock.fileno()), str(anchor), str(TEMPLATE)],
        pass_fds=[sock.fileno()],
        stderr=subprocess.PIPE,
        text=True,
    )
    sock.close()
    try:
        post(port, INITIALIZE)
        yield child, port
    finally:
        child.kill()


STAMP = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d dex-serve: "


def unstamped(logged: str) -> list[str]:
    """The log's lines without their stamps, once every line is seen to carry one."""
    lines = logged.splitlines()
    assert all(re.match(STAMP, line) for line in lines), logged
    return [re.sub(STAMP, "", line) for line in lines]


def next_line(child: subprocess.Popen[str]) -> str:
    """The child's next log line, waited on for no longer than the settle."""
    assert child.stderr is not None
    ready, _, _ = select.select([child.stderr], [], [], SETTLE)
    assert ready, "the child logged nothing more"
    return child.stderr.readline()


class TestTheLog:
    def test_it_holds_the_start_and_the_exit_and_nothing_else(self, anchor):
        with launched(anchor) as (child, port):
            post(port, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            with held_open(port) as connection:
                set_pin(anchor, "v99.0.0 def\n")
                read_to_close(connection)
            _, logged = child.communicate(timeout=SETTLE)
        assert child.returncode == 0
        assert unstamped(logged) == [
            f"dex-serve {VERSION} on 127.0.0.1:{port}, serving {COFFEE}",
            f"exiting: the anchor's pin moved from v{VERSION} abc to v99.0.0 def",
        ]

    def test_a_stop_from_launchd_is_said(self, anchor):
        with launched(anchor) as (child, port), held_open(port) as connection:
            child.send_signal(signal.SIGTERM)
            read_to_close(connection)
            _, logged = child.communicate(timeout=SETTLE)
        assert child.returncode == -signal.SIGTERM
        assert unstamped(logged) == [
            f"dex-serve {VERSION} on 127.0.0.1:{port}, serving {COFFEE}",
            "exiting: stopped by SIGTERM",
        ]

    def test_a_stop_during_an_exit_adds_no_second_line(self, anchor):
        with launched(anchor) as (child, port), held_open(port) as connection:
            started = next_line(child)
            set_pin(anchor, "v99.0.0 def\n")
            exiting = next_line(child)
            child.send_signal(signal.SIGTERM)
            read_to_close(connection)
            _, rest = child.communicate(timeout=SETTLE)
        assert unstamped(started + exiting + rest) == [
            f"dex-serve {VERSION} on 127.0.0.1:{port}, serving {COFFEE}",
            f"exiting: the anchor's pin moved from v{VERSION} abc to v99.0.0 def",
        ]


class Clock:
    def __init__(self, now: float) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def http_scope(path: str = "/mcp") -> dict[str, Any]:
    return {"type": "http", "path": path}


async def nothing_received() -> dict[str, Any]:
    return {"type": "http.disconnect"}


async def nothing_sent(_message: Any) -> None:
    return None


class TestActivity:
    def test_the_quiet_starts_with_the_layer(self):
        clock = Clock(5.0)

        async def app(*_: Any) -> None:
            return None

        activity = Activity(app, clock)
        clock.now = 12.0
        assert activity.quiet_for() == 7.0

    def test_a_request_is_never_quiet_while_it_runs(self):
        clock = Clock(0.0)
        seen = []

        async def app(*_: Any) -> None:
            seen.append(activity.quiet_for())

        activity = Activity(app, clock)
        asyncio.run(activity(http_scope(), nothing_received, nothing_sent))
        assert seen == [None]

    def test_the_quiet_runs_from_when_the_last_request_ended(self):
        clock = Clock(100.0)

        async def app(*_: Any) -> None:
            clock.now = 160.0

        activity = Activity(app, clock)
        asyncio.run(activity(http_scope(), nothing_received, nothing_sent))
        clock.now = 170.0
        assert activity.quiet_for() == 10.0

    def test_a_request_that_fails_still_ends(self):
        clock = Clock(0.0)

        async def app(*_: Any) -> None:
            raise RuntimeError

        activity = Activity(app, clock)
        with pytest.raises(RuntimeError):
            asyncio.run(activity(http_scope(), nothing_received, nothing_sent))
        assert activity.quiet_for() == 0.0

    def test_one_request_ending_leaves_another_open(self):
        clock = Clock(0.0)
        release = asyncio.Event()

        async def app(scope: MutableMapping[str, Any], *_: Any) -> None:
            if scope["path"] == "/slow":
                await release.wait()

        activity = Activity(app, clock)

        async def overlap() -> tuple[float | None, float | None]:
            async with asyncio.TaskGroup() as group:
                group.create_task(activity(http_scope("/slow"), nothing_received, nothing_sent))
                await asyncio.sleep(0)
                await activity(http_scope("/quick"), nothing_received, nothing_sent)
                during = activity.quiet_for()
                release.set()
            return during, activity.quiet_for()

        assert asyncio.run(overlap()) == (None, 0.0)

    def test_a_lifespan_event_is_not_a_request(self):
        clock = Clock(0.0)
        seen = []

        async def app(*_: Any) -> None:
            clock.now = 3.0
            seen.append(activity.quiet_for())

        activity = Activity(app, clock)
        asyncio.run(activity({"type": "lifespan"}, nothing_received, nothing_sent))
        assert seen == [3.0]
        assert activity.quiet_for() == 3.0


class TestIdleWait:
    def test_it_sleeps_to_the_moment_it_falls_idle(self, monkeypatch):
        clock = Clock(0.0)

        async def app(*_: Any) -> None:
            return None

        activity = Activity(app, clock)
        clock.now = 0.4
        slept: list[float] = []

        async def sleep(seconds: float) -> None:
            slept.append(seconds)
            clock.now += seconds

        monkeypatch.setattr(asyncio, "sleep", sleep)
        said = asyncio.run(_until_idle(activity, 1.0))
        assert slept == [pytest.approx(0.6)]
        assert said == "idle, nothing open for 1s"


def log_record(message: str, error: BaseException | None = None) -> logging.LogRecord:
    exc_info = (type(error), error, None) if error is not None else None
    return logging.LogRecord("uvicorn.error", logging.ERROR, __file__, 1, message, None, exc_info)


class TestExitCancellations:
    def test_a_cancelled_request_s_traceback_is_dropped(self):
        record = log_record("Exception in ASGI application", asyncio.CancelledError())
        assert not _ExitCancellations().filter(record)

    def test_uvicorn_s_count_of_cancelled_requests_is_dropped(self):
        record = log_record("Cancel %s running task(s), timeout graceful shutdown exceeded")
        assert not _ExitCancellations().filter(record)

    def test_any_other_fault_s_traceback_is_kept(self):
        record = log_record("Exception in ASGI application", RuntimeError("boom"))
        assert _ExitCancellations().filter(record)

    def test_a_line_with_no_traceback_is_kept(self):
        assert _ExitCancellations().filter(log_record("Application startup failed. Exiting."))
