"""Fixtures for the serve tests: two toy instances and an in-process client.

The instances are shaped like the repo's `example/` — a corpus item, its
digest, its enrichment, a wiki page, the lens.md stating what it reads for,
the taxonomy and its compiled map — times two, so fan-out, the instance
filter and the id namespace all have something to be wrong about.
`dex-books` is deliberately younger: no wiki, no taxonomy, no compiled map,
no lens.md, one item and its digest.

Every call goes through the SDK's in-memory transport: a real client session
against a real server, no subprocess and no socket. The one exception is
git: a capture commits, so the `repos` fixture makes the instances real
repositories and the assertions read real history.
"""

import json
import os
import shutil
import signal
import subprocess
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.client import Client
from mcp.server.mcpserver import MCPServer

from dex_engine.instance_map import write_map
from dex_engine.pipeline.types import Instance
from dex_engine.serve import launchd
from dex_engine.serve.roster import Roster, build_roster
from dex_engine.serve.server import build_server

COFFEE = "dex-coffee"
# The release the fixture server runs. No fixture instance is pinned to it,
# so every result carries notices unless a test pins one.
RELEASE = "v9.9.9"
BOOKS = "dex-books"
# The tree's own instance/ — the same files the wheel bundles at
# `dex_engine/instance`, which a source checkout has nowhere else.
TEMPLATE = Path(__file__).resolve().parents[2] / "instance"
LENS = """\
# dex-coffee

## Reads for

- brewing technique and recipes
- grinders and gear
"""
V60 = "2026-01-15-james-hoffmann-v60-technique-a1b2c3"
GRINDER = "2026-02-20-grinder-burr-alignment-b2c3d4"
BORGES = "2026-03-01-borges-labyrinths-c3d4e5"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _coffee(root: Path) -> None:
    write(root / "lens.md", LENS)
    write(
        root / "corpus" / "2026" / f"{V60}.md",
        f"""---
id: {V60}
source: manual
channel: inbox
shared_by: Lee
date: 2026-01-15
urls:
  - https://www.youtube.com/watch?v=example
kinds: [youtube]
status: enriched
enrichment: [youtube-f80fab.md]
---

**Lee** (2026-01-15):
The V60 technique video everyone cites.
""",
    )
    write(
        root / "state" / "digests" / f"{V60}.md",
        f"""---
id: {V60}
date: 2026-01-15
signal: high
topics: [pour-over, brewing-technique]
entities: [james-hoffmann, v60]
---
- The Hoffmann V60 method (2026-01): 60g/L dose, ~3:00 total brew, swirl instead of stir.
""",
    )
    write(
        root / "enrichment" / V60 / "youtube-f80fab.md",
        """---
url: https://www.youtube.com/watch?v=example
fetched: 2026-01-15
title: The Ultimate V60 Technique
---

## Transcript

Swirl the brewer gently after the bloom instead of stirring it.
""",
    )
    write(
        root / "corpus" / "2026" / f"{GRINDER}.md",
        f"""---
id: {GRINDER}
source: inbox
channel: inbox
shared_by: Lee
date: 2026-02-20
kinds: [text]
status: raw
enrichment: []
---

Burr alignment matters more than the grinder's price.
""",
    )
    write(
        root / "wiki" / "topics" / "pour-over.md",
        f"""---
topic: pour-over
generated: 2026-01-16
items: 1
---
# Pour-over

The starting recipe is 60g/L with a post-bloom swirl rather than a stir
`{V60}`. See [[brewing-technique]].
""",
    )
    write(
        root / "state" / "taxonomy.json",
        json.dumps(
            {
                "topics": {
                    "pour-over": {"description": "Filter brewing.", "items": [V60]},
                    "brewing-technique": {
                        "description": "Method across brew styles.",
                        "items": [V60, GRINDER],
                    },
                },
                "entities": {
                    "james-hoffmann": {"kind": "person", "raw": ["James Hoffmann", "Hoffmann"]}
                },
            }
        ),
    )
    write(root / "state" / "entity-members.json", json.dumps({"james-hoffmann": [V60]}))
    # The compiled map, from the same files the compile always reads — the
    # serve tools read it back verbatim. The same call renders
    # wiki/index.md, exactly as it stands in a live instance.
    write_map(Instance(root=root))


def _books(root: Path) -> None:
    write(
        root / "corpus" / "2026" / f"{BORGES}.md",
        f"""---
id: {BORGES}
source: inbox
channel: inbox
shared_by: Nat
date: 2026-03-01
kinds: [text]
status: raw
enrichment: []
---

Notes on Borges.
""",
    )
    write(
        root / "state" / "digests" / f"{BORGES}.md",
        f"""---
id: {BORGES}
date: 2026-03-01
signal: medium
topics: [short-fiction]
---
- The labyrinth is Borges' method for making a metaphysical claim legible.
""",
    )


@pytest.fixture
def roots(tmp_path: Path) -> list[Path]:
    """The two instance roots, coffee first."""
    _coffee(tmp_path / COFFEE)
    _books(tmp_path / BOOKS)
    return [tmp_path / COFFEE, tmp_path / BOOKS]


def git(root: Path, *args: str) -> str:
    """One git command in a fixture repo, run by the test itself."""
    return subprocess.run(  # noqa: S603 — test-built args, no shell
        ["git", "-C", str(root), *args],  # noqa: S607 — PATH resolution is the dependency contract
        capture_output=True,
        text=True,
        check=True,
    ).stdout


@pytest.fixture
def repos(roots: list[Path]) -> list[Path]:
    """The same roots, each a repository with the instance already committed."""
    if shutil.which("git") is None:
        pytest.skip("git is not on PATH")
    for root in roots:
        git(root, "init", "-q")
        git(root, "config", "user.name", "Test Owner")
        git(root, "config", "user.email", "owner@dex.test")
        # A capture commits as the owner, under whatever git config they
        # keep — so a maintainer running the suite with global commit
        # signing on would fail every one of these without this line.
        git(root, "config", "commit.gpgsign", "false")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "the instance so far")
    return roots


@pytest.fixture
def roster(roots: list[Path]) -> Roster:
    return build_roster(roots)


@pytest.fixture
def server(roster: Roster) -> MCPServer:
    return build_server(roster, template=TEMPLATE, release=RELEASE)


def drive(server: MCPServer, work: Callable[[Client], Awaitable[Any]]) -> Any:
    """Run one client conversation against the server, in this process."""

    async def conversation() -> Any:
        async with Client(server) as client:
            return await work(client)

    return anyio.run(conversation)


def call(server: MCPServer, tool: str, arguments: dict[str, Any] | None = None) -> Any:
    """Call one tool and return the raw CallToolResult."""
    return drive(server, lambda client: client.call_tool(tool, arguments or {}))


def record(server: MCPServer, tool: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """The object a tool returned."""
    result = call(server, tool, arguments)
    assert not result.is_error, result.content[0].text
    return result.structured_content


def hits(server: MCPServer, arguments: dict[str, Any]) -> list[Any]:
    """The hit rows one search returned, out from under the next line they ride with."""
    return record(server, "search", arguments)["hits"]


def refusal(server: MCPServer, tool: str, arguments: dict[str, Any] | None = None) -> str:
    """The message a tool refused with."""
    result = call(server, tool, arguments)
    assert result.is_error, result.structured_content
    return result.content[0].text


class FakeLaunchctl:
    """A launchctl that keeps one job's state in memory and logs each call.

    Each call is appended to ``log`` as ``launchctl <args>``, so a test can
    read it in order beside the other seams that write the same file. It
    behaves as the real one was seen to: ``bootout`` of a job not loaded
    fails; ``bootout`` of a loaded one returns at once while the job stays
    loaded for ``lingers`` more ``print`` calls, as a running server takes a
    moment to exit; and ``bootstrap`` fails while the job is still loaded,
    and for the first ``refusals`` calls whatever the state, with ``refusal``.
    A call whose verb is in ``unanswered`` changes nothing and ends as one
    killed at its timeout does, with a negative status.
    """

    def __init__(  # noqa: PLR0913 — one keyword per behaviour a test sets
        self,
        log: Path,
        *,
        loaded: bool = False,
        lingers: int = 0,
        refusals: int = 0,
        refusal: str = "Bootstrap failed: 5: Input/output error",
        unanswered: Sequence[str] = (),
    ) -> None:
        self.log = log
        self.loaded = loaded
        self.lingers = lingers
        self.refusals = refusals
        self.refusal = refusal
        self.unanswered = tuple(unanswered)
        self._exiting: int | None = None

    def __call__(self, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
        with self.log.open("a", encoding="utf-8") as out:
            out.write(" ".join(["launchctl", *args]) + "\n")
        verb = args[0]
        if verb in self.unanswered:
            return subprocess.CompletedProcess(
                ["launchctl", *args], -signal.SIGKILL, "", "no answer in 30 seconds"
            )
        if verb == "bootout":
            if not self.loaded:
                return self._ended(args, "Boot-out failed: 3: No such process")
            if self.lingers:
                self._exiting = self.lingers
            else:
                self.loaded = False
        elif verb == "print":
            self._tick()
            return self._ended(args, None if self.loaded else "Could not find service")
        elif verb == "bootstrap":
            if self.loaded or self.refusals:
                self.refusals = max(self.refusals - 1, 0)
                return self._ended(args, self.refusal)
            self.loaded = True
        return self._ended(args, None)

    def _tick(self) -> None:
        """One more look at an exiting job: it is gone once its lingering is spent."""
        if self._exiting is None:
            return
        if self._exiting == 0:
            self.loaded = False
            self._exiting = None
        else:
            self._exiting -= 1

    @staticmethod
    def _ended(args: Sequence[str], stderr: str | None) -> subprocess.CompletedProcess[str]:
        code = 0 if stderr is None else 1
        return subprocess.CompletedProcess(["launchctl", *args], code, "", stderr or "")


class FakeAnswer:
    """An answer check that logs the address it was asked about, and fails if told to."""

    def __init__(self, log: Path, error: str | None = None) -> None:
        self.log = log
        self.error = error

    def __call__(self, address: str, *, home: Path | None) -> None:
        self.home = home
        with self.log.open("a", encoding="utf-8") as out:
            out.write(f"answer {address}\n")
        if self.error is not None:
            raise ValueError(self.error)


# A throwaway job, so nothing here could name the real one even by mistake.
JOB = "com.example.dex-test"
JOB_PORT = 47999
JOB_URL = launchd.url(JOB_PORT)
UID = os.getuid()


BOOTOUT = f"launchctl bootout gui/{UID}/{JOB}"
PRINT = f"launchctl print gui/{UID}/{JOB}"


def load(home: Path) -> list[str]:
    """What loading the throwaway job asks launchctl, once nothing holds the label."""
    return [BOOTOUT, PRINT, f"launchctl bootstrap gui/{UID} {launchd.plist_path(JOB, home)}"]
