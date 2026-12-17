"""Tests for serve/launchd.py: the job's plist, its loading, its read-back, and the answer check.

Nothing here reaches launchd: every ``launchctl`` call goes to a fake, and
every job is a throwaway label under the test's own home. The answer check is
the one part tested against a real socket, a tiny HTTP server on a free port.
"""

import json
import os
import plistlib
import re
import socket
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dex_engine.serve import launchd

from .conftest import FakeLaunchctl

JOB = "com.example.dex-test"
JOB_PORT = 47999
UID = os.getuid()
SERVICE = f"gui/{UID}/{JOB}"


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The default home is the test's, so a default left in place writes nothing real."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


@pytest.fixture
def log(tmp_path: Path) -> Path:
    return tmp_path / "calls.log"


def calls(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def instances(tmp_path: Path) -> tuple[Path, list[Path]]:
    """An anchor and the two roots it serves, as absolute paths."""
    anchor = tmp_path / "dex-coffee"
    return anchor, [anchor, tmp_path / "dex-books"]


class TestWhere:
    def test_the_real_job_s_label(self):
        assert launchd.LABEL == "com.github.leeovery.dex.serve"

    def test_the_real_url(self):
        assert launchd.url() == "http://127.0.0.1:47811/mcp"

    def test_the_plist_is_a_launch_agent_named_for_its_label(self, home):
        assert launchd.plist_path() == (
            home / "Library" / "LaunchAgents" / "com.github.leeovery.dex.serve.plist"
        )

    def test_the_log_is_in_the_user_s_logs(self, home):
        assert launchd.log_path() == home / "Library" / "Logs" / "dex-serve.log"

    def test_a_throwaway_job_lives_where_it_is_told(self, tmp_path):
        assert launchd.plist_path(JOB, tmp_path) == (
            tmp_path / "Library" / "LaunchAgents" / f"{JOB}.plist"
        )
        assert launchd.url(JOB_PORT) == f"http://127.0.0.1:{JOB_PORT}/mcp"


class TestRender:
    def test_the_plist_exactly(self, tmp_path):
        anchor, roots = instances(tmp_path)
        rendered = launchd.render(
            anchor,
            roots,
            path="/opt/homebrew/bin:/usr/bin",
            label=JOB,
            port=JOB_PORT,
            home=tmp_path,
        )
        log = str(tmp_path / "Library" / "Logs" / "dex-serve.log")
        # No RunAtLoad and no KeepAlive: launchd starts the server on a
        # connection, and a server that exits stays down until the next one.
        assert plistlib.loads(rendered) == {
            "Label": JOB,
            "ProgramArguments": [
                str(anchor / "bin" / "dex"),
                "serve",
                "--launchd",
                "--anchor",
                str(anchor),
                "--instance",
                str(roots[0]),
                "--instance",
                str(roots[1]),
            ],
            "Sockets": {
                "Listeners": {
                    "SockNodeName": "127.0.0.1",
                    "SockServiceName": str(JOB_PORT),
                    "SockType": "stream",
                }
            },
            "EnvironmentVariables": {"PATH": "/opt/homebrew/bin:/usr/bin"},
            "StandardOutPath": log,
            "StandardErrorPath": log,
        }

    def test_it_is_an_xml_plist(self, tmp_path):
        anchor, roots = instances(tmp_path)
        assert launchd.render(anchor, roots, path="/usr/bin").startswith(b"<?xml")


def install(
    tmp_path: Path,
    launchctl: FakeLaunchctl,
    *,
    roots: list[Path] | None = None,
    slept: list[float] | None = None,
) -> None:
    """Install the throwaway job under ``tmp_path``, serving ``roots`` (default: both)."""
    anchor, both = instances(tmp_path)
    launchd.install(
        anchor,
        both if roots is None else roots,
        path="/usr/bin",
        label=JOB,
        port=JOB_PORT,
        home=tmp_path,
        launchctl=launchctl,
        sleep=(slept if slept is not None else []).append,
    )


def plist(tmp_path: Path) -> Path:
    return launchd.plist_path(JOB, tmp_path)


class TestInstall:
    def test_it_writes_the_plist_then_loads_the_job(self, tmp_path, log):
        launchctl = FakeLaunchctl(log)
        install(tmp_path, launchctl)
        anchor, roots = instances(tmp_path)
        assert plist(tmp_path).read_bytes() == launchd.render(
            anchor, roots, path="/usr/bin", label=JOB, port=JOB_PORT, home=tmp_path
        )
        assert calls(log) == [
            f"launchctl bootout {SERVICE}",
            f"launchctl print {SERVICE}",
            f"launchctl bootstrap gui/{UID} {plist(tmp_path)}",
        ]
        assert launchctl.loaded

    def test_the_log_has_a_folder_to_go_in(self, tmp_path, log):
        install(tmp_path, FakeLaunchctl(log))
        assert launchd.log_path(tmp_path).parent.is_dir()

    def test_a_running_server_is_waited_out_before_the_load(self, tmp_path, log):
        # bootout returns once it has signalled the server, and launchd
        # refuses to load the label again until the server has exited.
        launchctl = FakeLaunchctl(log, loaded=True, lingers=3)
        slept: list[float] = []
        install(tmp_path, launchctl, slept=slept)
        assert calls(log) == [
            f"launchctl bootout {SERVICE}",
            *[f"launchctl print {SERVICE}"] * 4,
            f"launchctl bootstrap gui/{UID} {plist(tmp_path)}",
        ]
        assert slept == [0.1, 0.1, 0.1]
        assert launchctl.loaded

    def test_a_server_that_never_exits_is_waited_for_ten_seconds(self, tmp_path, log):
        launchctl = FakeLaunchctl(log, loaded=True, lingers=10_000)
        slept: list[float] = []
        with pytest.raises(ValueError, match="still held"):
            install(tmp_path, launchctl, slept=slept)
        assert sum(slept) == pytest.approx(10.0)
        assert not any("bootstrap" in line for line in calls(log))

    def test_the_same_job_already_loaded_is_left_running(self, tmp_path, log):
        launchctl = FakeLaunchctl(log)
        install(tmp_path, launchctl)
        before = calls(log)
        install(tmp_path, launchctl)
        assert calls(log)[len(before) :] == [f"launchctl print {SERVICE}"]

    def test_the_same_plist_not_loaded_is_loaded(self, tmp_path, log):
        install(tmp_path, FakeLaunchctl(log))
        launchctl = FakeLaunchctl(log)
        install(tmp_path, launchctl)
        assert launchctl.loaded

    def test_a_changed_job_replaces_the_loaded_one(self, tmp_path, log):
        launchctl = FakeLaunchctl(log)
        anchor, _ = instances(tmp_path)
        install(tmp_path, launchctl)
        before = calls(log)
        install(tmp_path, launchctl, roots=[anchor])
        assert calls(log)[len(before) :] == [
            f"launchctl bootout {SERVICE}",
            f"launchctl print {SERVICE}",
            f"launchctl bootstrap gui/{UID} {plist(tmp_path)}",
        ]
        assert launchd.read_job(label=JOB, home=tmp_path) == launchd.Served(anchor, (anchor,))

    def test_a_refused_load_says_what_launchd_said(self, tmp_path, log):
        with pytest.raises(ValueError, match="Bootstrap failed: 5: Input/output error"):
            install(tmp_path, FakeLaunchctl(log, refusals=1))

    def test_a_silent_refusal_still_says_how_it_ended(self, tmp_path, log):
        with pytest.raises(ValueError, match="exit 1"):
            install(tmp_path, FakeLaunchctl(log, refusals=1, refusal=""))


class TestSaved:
    def test_no_plist_is_none(self, tmp_path):
        assert launchd.saved(JOB, tmp_path) is None

    def test_the_plist_s_bytes(self, tmp_path, log):
        install(tmp_path, FakeLaunchctl(log))
        assert launchd.saved(JOB, tmp_path) == plist(tmp_path).read_bytes()


class TestRestore:
    def test_a_failed_reinstall_is_put_back(self, tmp_path, log):
        launchctl = FakeLaunchctl(log)
        anchor, _ = instances(tmp_path)
        install(tmp_path, launchctl)
        previous = launchd.saved(JOB, tmp_path)
        launchctl.refusals = 1
        with pytest.raises(ValueError, match="Input/output error"):
            install(tmp_path, launchctl, roots=[anchor])
        launchd.restore(previous, label=JOB, home=tmp_path, launchctl=launchctl, sleep=[].append)
        assert plist(tmp_path).read_bytes() == previous
        assert launchctl.loaded
        assert calls(log)[-1] == f"launchctl bootstrap gui/{UID} {plist(tmp_path)}"

    def test_a_running_server_is_waited_out_before_the_reload(self, tmp_path, log):
        install(tmp_path, FakeLaunchctl(log))
        previous = launchd.saved(JOB, tmp_path)
        launchctl = FakeLaunchctl(log, loaded=True, lingers=2)
        slept: list[float] = []
        launchd.restore(previous, label=JOB, home=tmp_path, launchctl=launchctl, sleep=slept.append)
        assert slept == [0.1, 0.1]
        assert launchctl.loaded

    def test_nothing_before_waits_out_a_running_server_before_the_plist_goes(self, tmp_path, log):
        install(tmp_path, FakeLaunchctl(log))
        launchctl = FakeLaunchctl(log, loaded=True, lingers=2)
        slept: list[float] = []
        launchd.restore(None, label=JOB, home=tmp_path, launchctl=launchctl, sleep=slept.append)
        assert slept == [0.1, 0.1]
        assert not plist(tmp_path).exists()

    def test_nothing_before_is_nothing_after(self, tmp_path, log):
        launchctl = FakeLaunchctl(log)
        install(tmp_path, launchctl)
        launchd.restore(None, label=JOB, home=tmp_path, launchctl=launchctl, sleep=[].append)
        assert not plist(tmp_path).exists()
        assert not launchctl.loaded


class TestLoad:
    def test_it_loads_the_plist_as_it_stands(self, tmp_path, log):
        install(tmp_path, FakeLaunchctl(log))
        before = plist(tmp_path).read_bytes()
        launchctl = FakeLaunchctl(log)
        launchd.load(label=JOB, home=tmp_path, launchctl=launchctl, sleep=[].append)
        assert calls(log)[-3:] == [
            f"launchctl bootout {SERVICE}",
            f"launchctl print {SERVICE}",
            f"launchctl bootstrap gui/{UID} {plist(tmp_path)}",
        ]
        assert plist(tmp_path).read_bytes() == before
        assert launchctl.loaded

    def test_a_running_server_is_waited_out_before_the_load(self, tmp_path, log):
        install(tmp_path, FakeLaunchctl(log))
        launchctl = FakeLaunchctl(log, loaded=True, lingers=2)
        slept: list[float] = []
        launchd.load(label=JOB, home=tmp_path, launchctl=launchctl, sleep=slept.append)
        assert slept == [0.1, 0.1]
        assert launchctl.loaded

    def test_a_refused_load_says_what_launchd_said(self, tmp_path, log):
        install(tmp_path, FakeLaunchctl(log))
        with pytest.raises(ValueError, match="Input/output error"):
            launchd.load(
                label=JOB, home=tmp_path, launchctl=FakeLaunchctl(log, refusals=1), sleep=[].append
            )


class TestUninstall:
    def test_it_unloads_and_deletes_the_plist(self, tmp_path, log):
        launchctl = FakeLaunchctl(log)
        install(tmp_path, launchctl)
        launchd.uninstall(label=JOB, home=tmp_path, launchctl=launchctl, sleep=[].append)
        assert not plist(tmp_path).exists()
        assert not launchctl.loaded

    def test_it_waits_for_a_running_server_to_go(self, tmp_path, log):
        launchctl = FakeLaunchctl(log, loaded=True, lingers=2)
        slept: list[float] = []
        launchd.uninstall(label=JOB, home=tmp_path, launchctl=launchctl, sleep=slept.append)
        assert slept == [0.1, 0.1]
        assert not launchctl.loaded

    def test_a_file_where_its_folder_should_be_is_already_uninstalled(self, tmp_path, log):
        (tmp_path / "Library").write_text("not a folder")
        launchd.uninstall(label=JOB, home=tmp_path, launchctl=FakeLaunchctl(log))
        assert (tmp_path / "Library").read_text() == "not a folder"

    def test_nothing_installed_is_already_uninstalled(self, tmp_path, log):
        launchd.uninstall(label=JOB, home=tmp_path, launchctl=FakeLaunchctl(log))
        assert calls(log) == [f"launchctl bootout {SERVICE}", f"launchctl print {SERVICE}"]


class TestRunLaunchctl:
    """Never run for real here: ``subprocess.run`` is replaced, so launchd is never asked."""

    def test_every_call_is_bounded(self, monkeypatch):
        asked: dict[str, object] = {}

        def finished(argv, **kwargs):
            asked.update(kwargs, argv=argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        monkeypatch.setattr(subprocess, "run", finished)
        assert launchd.run_launchctl(["print", "gui/0/com.example.x"]).returncode == 0
        assert asked["argv"] == ["/bin/launchctl", "print", "gui/0/com.example.x"]
        assert asked["timeout"] == launchd.LAUNCHCTL_TIMEOUT == 30

    def test_a_failing_call_returns_how_it_ended_and_what_it_said(self, monkeypatch):
        real = subprocess.run

        def stand_in(_argv, **kwargs):
            return real(["/bin/sh", "-c", "echo out; echo err >&2; exit 3"], **kwargs)

        monkeypatch.setattr(subprocess, "run", stand_in)
        done = launchd.run_launchctl(["bootstrap", "gui/0", "x.plist"])
        assert (done.returncode, done.stdout, done.stderr) == (3, "out\n", "err\n")

    def test_a_call_that_never_finishes_has_failed(self, monkeypatch):
        def hung(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        monkeypatch.setattr(subprocess, "run", hung)
        done = launchd.run_launchctl(["bootstrap", "gui/0", "x.plist"])
        # Killed, as subprocess leaves a process it timed out: a failure to
        # whatever checks for success, and no answer to whatever asks.
        assert done.returncode < 0
        assert (done.args, done.stdout) == (["/bin/launchctl", "bootstrap", "gui/0", "x.plist"], "")
        assert done.stderr == "no answer in 30 seconds"


class TestUnanswered:
    """A look at the job that launchctl never finished is no answer, never "not loaded"."""

    def test_it_is_no_answer(self, log):
        launchctl = FakeLaunchctl(log, loaded=True, unanswered=["print"])
        assert launchd.loaded(label=JOB, launchctl=launchctl) is None

    def test_an_uninstall_keeps_the_plist_of_a_job_it_cannot_see_go(self, tmp_path, log):
        launchctl = FakeLaunchctl(log)
        install(tmp_path, launchctl)
        launchctl.unanswered = ("print",)
        with pytest.raises(ValueError, match="would not say whether"):
            launchd.uninstall(label=JOB, home=tmp_path, launchctl=launchctl, sleep=[].append)
        assert plist(tmp_path).exists()

    def test_a_reinstall_of_the_same_job_leaves_it_running(self, tmp_path, log):
        launchctl = FakeLaunchctl(log)
        install(tmp_path, launchctl)
        launchctl.unanswered = ("print",)
        before = calls(log)
        install(tmp_path, launchctl)
        assert calls(log)[len(before) :] == [f"launchctl print {SERVICE}"]
        assert launchctl.loaded

    def test_a_changed_job_is_not_loaded_over_one_that_may_still_run(self, tmp_path, log):
        launchctl = FakeLaunchctl(log)
        install(tmp_path, launchctl)
        launchctl.unanswered = ("print",)
        anchor, _ = instances(tmp_path)
        with pytest.raises(ValueError, match="would not say whether"):
            install(tmp_path, launchctl, roots=[anchor])
        assert not any("bootstrap" in line for line in calls(log)[3:])


class TestLoaded:
    def test_a_job_launchd_prints_is_loaded(self, log):
        assert launchd.loaded(label=JOB, launchctl=FakeLaunchctl(log, loaded=True))
        assert calls(log) == [f"launchctl print {SERVICE}"]

    def test_a_job_launchd_cannot_print_is_not(self, log):
        assert not launchd.loaded(label=JOB, launchctl=FakeLaunchctl(log))


class TestReadJob:
    def test_what_render_writes_reads_back(self, tmp_path):
        anchor, roots = instances(tmp_path)
        plist = launchd.plist_path(JOB, tmp_path)
        plist.parent.mkdir(parents=True)
        plist.write_bytes(launchd.render(anchor, roots, path="/usr/bin", label=JOB, home=tmp_path))
        assert launchd.read_job(label=JOB, home=tmp_path) == launchd.Served(anchor, tuple(roots))

    def test_the_real_label_under_the_default_home(self, tmp_path):
        anchor, roots = instances(tmp_path)
        plist = launchd.plist_path()
        plist.parent.mkdir(parents=True)
        plist.write_bytes(launchd.render(anchor, roots, path="/usr/bin"))
        assert launchd.read_job() == launchd.Served(anchor, tuple(roots))

    def test_no_plist_is_no_job(self, tmp_path):
        assert launchd.read_job(label=JOB, home=tmp_path) is None

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(b"not a plist", id="not a plist"),
            pytest.param(b"<?xml version='1.0'?><plist><dict><key>a</key>", id="cut short"),
            pytest.param(plistlib.dumps(["a list"]), id="not a dictionary"),
            pytest.param(plistlib.dumps({"Label": JOB}), id="no program"),
            pytest.param(plistlib.dumps({"ProgramArguments": "dex"}), id="program not a list"),
            pytest.param(plistlib.dumps({"ProgramArguments": ["dex", 1]}), id="not all strings"),
            pytest.param(
                plistlib.dumps({"ProgramArguments": ["dex", "serve", "--instance", "/a"]}),
                id="no anchor",
            ),
        ],
    )
    def test_a_plist_it_did_not_write_is_no_job(self, tmp_path, content):
        plist = launchd.plist_path(JOB, tmp_path)
        plist.parent.mkdir(parents=True)
        plist.write_bytes(content)
        assert launchd.read_job(label=JOB, home=tmp_path) is None


DEX_ANSWER = {
    "jsonrpc": "2.0",
    "id": 1,
    "result": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "serverInfo": {"name": "dex", "version": "0.0.0"},
    },
}


class Answering:
    """A tiny HTTP server that answers every POST with one status and body, and keeps each request.

    Each request is kept as ``(path, headers, body)``.
    """

    def __init__(self, status: int, body: bytes, port: int = 0) -> None:
        self.status = status
        self.body = body
        self.requests: list[tuple[str, dict[str, str], bytes]] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("content-length", "0"))
                owner.requests.append((self.path, dict(self.headers), self.rfile.read(length)))
                self.send_response(owner.status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(owner.body)))
                self.end_headers()
                self.wfile.write(owner.body)

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002 — the stdlib names it
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/mcp"
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


@pytest.fixture
def answering() -> Iterator[list[Answering]]:
    """Servers a test starts, every one shut down after it."""
    started: list[Answering] = []
    yield started
    for server in started:
        server.close()


def serve(started: list[Answering], status: int, body: object, port: int = 0) -> Answering:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
    server = Answering(status, raw, port)
    started.append(server)
    return server


class Clock:
    """Monotonic seconds that move only when something sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def closed_port() -> int:
    """A loopback port nothing listens on."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class TestAwaitAnswer:
    def test_the_dex_server_s_answer_is_accepted(self, answering):
        server = serve(answering, 200, DEX_ANSWER)
        launchd.await_answer(server.url)
        assert len(server.requests) == 1

    def test_it_asks_with_an_mcp_initialize(self, answering):
        server = serve(answering, 200, DEX_ANSWER)
        launchd.await_answer(server.url)
        path, headers, body = server.requests[0]
        assert path == "/mcp"
        assert headers["Content-Type"] == "application/json"
        assert headers["Accept"] == "application/json, text/event-stream"
        message = json.loads(body)
        assert message["jsonrpc"] == "2.0"
        assert message["method"] == "initialize"
        assert {"protocolVersion", "capabilities", "clientInfo"} <= message["params"].keys()

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param(
                {**DEX_ANSWER, "result": {"serverInfo": {"name": "other"}}}, id="another server"
            ),
            pytest.param({"jsonrpc": "2.0", "id": 1, "error": {"code": -1}}, id="an error"),
            pytest.param({**DEX_ANSWER, "result": {"serverInfo": "dex"}}, id="malformed info"),
            pytest.param(["dex"], id="not an object"),
            pytest.param(b"<html>dex</html>", id="not json"),
        ],
    )
    def test_an_answer_that_is_not_dex_s_is_refused(self, answering, body):
        server = serve(answering, 200, body)
        with pytest.raises(ValueError, match="not as the dex server"):
            launchd.await_answer(server.url)

    def test_a_refusal_is_final(self, answering):
        # What answers on the port will answer the same way again: waiting
        # out the minute would only delay saying so.
        server = serve(answering, 421, b"")
        clock = Clock()
        with pytest.raises(ValueError, match="HTTP 421"):
            launchd.await_answer(server.url, clock=clock, sleep=clock.sleep)
        assert clock.slept == []
        assert len(server.requests) == 1

    def test_something_that_does_not_speak_http_is_refused(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]

            def babble() -> None:
                conn, _ = listener.accept()
                with conn:
                    conn.recv(65536)
                    conn.sendall(b"SSH-2.0-OpenSSH_9.9\r\n")

            thread = threading.Thread(target=babble, daemon=True)
            thread.start()
            with pytest.raises(ValueError, match="not as the dex server"):
                launchd.await_answer(f"http://127.0.0.1:{port}/mcp")
            thread.join()

    def test_a_proxy_in_the_environment_is_not_used(self, answering, monkeypatch):
        dead = f"http://127.0.0.1:{closed_port()}"
        for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.setenv(name, dead)
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        server = serve(answering, 200, DEX_ANSWER)
        launchd.await_answer(server.url)
        assert len(server.requests) == 1

    def test_a_connection_dropped_before_any_answer_is_tried_again(self):
        # A server that accepts and then dies without a status line is a
        # server not up yet, not one that answered as something else.
        clock = Clock()
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(5)
            port = listener.getsockname()[1]
            dropped: list[int] = []

            def drop() -> None:
                for _ in range(4):
                    conn, _ = listener.accept()
                    conn.recv(65536)
                    conn.close()
                    dropped.append(1)

            thread = threading.Thread(target=drop, daemon=True)
            thread.start()
            with pytest.raises(ValueError, match="no answer") as refused:
                launchd.await_answer(
                    f"http://127.0.0.1:{port}/mcp", timeout=2, clock=clock, sleep=clock.sleep
                )
            thread.join()
        assert len(dropped) == 4
        assert str(launchd.log_path()) in str(refused.value)

    def test_a_success_that_is_not_200_is_refused(self, answering):
        server = serve(answering, 202, DEX_ANSWER)
        with pytest.raises(ValueError, match=f"^{re.escape(server.url)} answered HTTP 202"):
            launchd.await_answer(server.url)

    def test_a_server_that_takes_the_request_and_never_answers_fails_at_the_deadline(self):
        clock = Clock()
        clock.now = 1000.0
        refused: list[ValueError] = []
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            address = f"http://127.0.0.1:{listener.getsockname()[1]}/mcp"

            def wait() -> None:
                try:
                    launchd.await_answer(address, timeout=1, clock=clock, sleep=clock.sleep)
                except ValueError as e:
                    refused.append(e)

            thread = threading.Thread(target=wait, daemon=True)
            thread.start()
            thread.join(10)
        assert not thread.is_alive()
        assert "within 1 seconds (timed out)" in str(refused[0])

    def test_no_answer_is_waited_for_until_the_deadline(self):
        clock = Clock()
        address = f"http://127.0.0.1:{closed_port()}/mcp"
        with pytest.raises(ValueError, match="no answer") as refused:
            launchd.await_answer(address, timeout=2, clock=clock, sleep=clock.sleep)
        assert clock.slept == [0.5, 0.5, 0.5]
        assert "within 2 seconds" in str(refused.value)
        assert "Connection refused" in str(refused.value)

    def test_no_answer_names_the_log_of_the_job_s_home(self, tmp_path):
        clock = Clock()
        address = f"http://127.0.0.1:{closed_port()}/mcp"
        with pytest.raises(ValueError, match="no answer") as refused:
            launchd.await_answer(
                address, timeout=1, clock=clock, sleep=clock.sleep, home=tmp_path / "elsewhere"
            )
        assert str(launchd.log_path(tmp_path / "elsewhere")) in str(refused.value)

    def test_a_server_that_comes_up_late_is_waited_for(self, answering):
        clock = Clock()
        port = closed_port()
        late: list[Answering] = []

        def sleep(seconds: float) -> None:
            clock.sleep(seconds)
            if not late:
                late.append(serve(answering, 200, DEX_ANSWER, port))

        launchd.await_answer(f"http://127.0.0.1:{port}/mcp", clock=clock, sleep=sleep)
        assert clock.slept == [0.5]
        assert len(late[0].requests) == 1

    def test_it_waits_a_minute_by_default(self):
        assert launchd.ANSWER_WAIT == 60.0
