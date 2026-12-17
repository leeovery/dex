"""Wiring the library onto MCP: seven tools, the map resources, the steering, the prompt.

The only thing this layer decides is how a refusal reaches the caller. Only
a :class:`ToolError`'s text is passed on; every other exception is logged
here and answered with a generic line, so the library's anticipated
refusals — an unknown instance, an id that names nothing, a capture with
nothing in it — are restated as that type, and a genuine crash stays
unexplained on purpose.

The tool docstrings are the descriptions the client sees on every call, so
each carries its one steering sentence and stops. The longer prose — the
connect-time instructions, the next-move footers — is ``steering``'s.
"""

import contextlib
import datetime
import threading
from collections.abc import Callable, Iterable
from importlib.resources.abc import Traversable
from typing import TypeVar

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.resources import FileResource

from dex_engine.template import bundled_template
from dex_engine.version import engine_version

from . import library, steering
from .roster import NotFoundError, Roster

__all__ = ["build_server"]

_Read = TypeVar("_Read")

# The three files that hold an instance's map. Attached per instance so a
# model starts a conversation holding the shape of the corpus rather than
# probing for it — and so a resource-capable client can pull the whole
# compiled artifact without it transiting the graph tool's trimmed view.
_MAPS = (
    ("wiki/index.md", "text/markdown", "the wiki's index of pages"),
    ("state/taxonomy.json", "application/json", "the topic and entity namespace"),
    ("state/map.json", "application/json", "the compiled map: every topic, entity and edge"),
)


def build_server(
    roster: Roster, *, template: Traversable | None = None, release: str | None = None
) -> MCPServer:
    """Build the MCP server that serves ``roster``.

    Args:
        roster: The instances to serve.
        template: Template override for tests; ``None`` uses the wheel's
            bundled ``instance/`` tree, which is where the dex-query
            procedure the prompt serves lives, and the seed lens whose
            placeholder lines the instructions never read as a lens.
        release: The release this server runs, as a pin names it, which
            every result checks the instances it draws on against; ``None``
            is the installed engine's own.

    Returns:
        The server, tools, resources and prompt attached, not yet listening.
    """
    tpl = template if template is not None else bundled_template()
    version = engine_version()
    server = MCPServer("dex", version=version, instructions=steering.instructions(roster, tpl))
    _add_tools(server, roster, release if release is not None else f"v{version}")
    _add_resources(server, roster)
    _add_prompt(server, tpl)
    return server


def _add_tools(server: MCPServer, roster: Roster, release: str) -> None:
    """Attach the six reads and the one write, each closing over the roster.

    The SDK runs each tool in a worker thread, and one server can take every
    session on the machine, so two captures can arrive at once. Each instance
    has its own lock, held across the capture's git work — the one thing it
    guards is the instance's index — so captures into one instance run one at
    a time while captures into different instances still run side by side.
    """
    capturing = {name: threading.Lock() for name in roster.instances}

    def stated(read: Callable[[], _Read], drawn_on: Iterable[str]) -> _Read:
        """Run one read, restating its refusal as the error the caller can read.

        The refusal carries the same release notices a result would: an
        instance synced past this server can fail a read only because its
        files moved on, and the caller must not be sent to mend a file that
        is not broken.
        """
        try:
            return read()
        except ValueError as e:
            said = [str(e), *library.notices(roster, drawn_on, release)]
            raise ToolError("\n\n".join(said)) from e

    @server.tool()
    def search(query: str, instance: str | None = None) -> library.Search:
        """Search dex for text: candidate probes, rarely the answer.

        Expect to reformulate and call again.

        Args:
            query: Plain text, matched case-insensitively and literally
                across digests, corpus items and wiki pages.
            instance: Restrict to one instance; omit to search all of them.

        Returns:
            One row per hit, tagged with the instance it came from. Rows of
            type ``item`` open with ``fetch(id)``; rows of type ``page``
            open with ``page(name, instance)``.
        """
        return stated(
            lambda: library.search(roster, query, instance=instance, release=release),
            [instance] if instance is not None else roster.instances,
        )

    @server.tool()
    def fetch(id: str, full: bool = False) -> library.Item:  # noqa: A002, FBT001, FBT002 — the wire contract's own names
        """Read one item: its digest, the owner's verbatim note, and its provenance.

        Where a probe ends: this is material to answer from, and its id is
        what the answer cites.

        Args:
            id: A namespaced item id, as a search states it.
            full: Also return the fetched source text behind the item.

        Returns:
            The item.
        """
        return stated(
            lambda: library.fetch(roster, id, full=full, release=release),
            _owner(roster, id),
        )

    @server.tool()
    def page(name: str, instance: str) -> library.Page:
        """Read one wiki page's markdown by name: the owner's map of a subject.

        It cites the items it was written from — keep following it outward.

        Args:
            name: The page name as it is spelled inside a ``[[wikilink]]``,
                with or without the ``.md`` suffix.
            instance: Which instance's wiki holds it.

        Returns:
            The page's body, and the wikilinks in it, each resolvable by
            another ``page`` call.
        """
        return stated(
            lambda: library.page(roster, name, instance, release=release),
            [instance],
        )

    @server.tool()
    def topics(instance: str) -> library.Topics:
        """List every topic one instance files under, from its compiled map.

        The opening move for "what does this instance hold" — a topic with
        a page opens with `page(name, instance)`.

        Args:
            instance: Which instance's map to read.

        Returns:
            Every topic: its description, how many items it files, whether
            a wiki page maps it, and its newest member's share date.
        """
        return stated(
            lambda: library.topics(roster, instance, release=release),
            [instance],
        )

    @server.tool()
    def entities(instance: str) -> library.Entities:
        """List every entity one instance tracks, from its compiled map.

        Aliases are the owner's own spellings — ready-made `search` terms.

        Args:
            instance: Which instance's map to read.

        Returns:
            Every entity: its kind, its aliases, how many items it reaches,
            and whether a wiki page maps it.
        """
        return stated(
            lambda: library.entities(roster, instance, release=release),
            [instance],
        )

    @server.tool()
    def graph(
        instance: str,
        around: str | None = None,
        min_weight: int | None = None,
        full: bool = False,  # noqa: FBT001, FBT002 — the wire contract's own names
    ) -> library.Graph:
        """Read how one instance's topics and entities relate, from its compiled map.

        `wikilink` edges are curated pointers between pages; a `shared-items`
        weight counts the items two names file together.

        Args:
            instance: Which instance's map to read.
            around: A name from `topics` or `entities`: every edge touching
                it, all types and weights, uncapped.
            min_weight: Drop `shared-items` edges lighter than this;
                `wikilink` edges carry no weight and always pass.
            full: Every edge in the map, uncapped — not alongside `around`.

        Returns:
            The typed edges: `wikilink` directed, `shared-items` undirected
            and weighted. The bare call is the topic-to-topic view, trimmed
            to every wikilink edge and the heaviest shared-items ones when
            the map is large; `total` counts the whole map, and `next` says
            how to widen.
        """
        return stated(
            lambda: library.graph(
                roster, instance, around=around, min_weight=min_weight, full=full, release=release
            ),
            [instance],
        )

    @server.tool()
    def capture(instance: str, url: str = "", note: str = "") -> library.Capture:
        """Save a link and/or a note into one instance's inbox, and commit it.

        A suggestion, not a corpus entry: the instance reads it through its
        lens when it next processes the inbox.

        Args:
            instance: Which instance to capture into. Capture into the one
                the owner names; when this server serves a single instance,
                capture there without asking; otherwise ask the owner which
                instance, or which ones, before saving. Never choose from the
                content: any link can belong in any instance, depending on
                the lens the owner wants it read through.
            url: The link being saved, if there is one.
            note: Why it is worth saving, in the owner's own words. Often
                the more valuable half; pass it verbatim.

        Returns:
            The capture file's path, and whether the commit followed it.
        """
        # An instance this server does not serve takes no lock: the
        # library refuses it by name.
        with capturing.get(instance) or contextlib.nullcontext():
            return stated(
                lambda: library.capture(
                    roster, instance=instance, url=url, note=note, now=_now(), release=release
                ),
                [instance],
            )


def _owner(roster: Roster, item_id: str) -> list[str]:
    """The served instance an item id names, or nothing when the id names none."""
    try:
        name, _, _ = roster.resolve(item_id)
    except NotFoundError:
        return []
    return [name]


def _now() -> datetime.datetime:
    """The local wall clock the capture stamp is written from.

    Local, where the rest of the engine stamps UTC: this one becomes a
    filename that every other capture client writes from its own wall clock,
    and that the processor reads back as the day the owner captured.
    """
    return datetime.datetime.now(tz=datetime.UTC).astimezone()


def _add_prompt(server: MCPServer, template: Traversable) -> None:
    """Offer the dex-query procedure itself, for a caller who wants the deep pull.

    Read from the bundled skill at call time, never composed here: the skill
    is the procedure's one home, and serving its text is what keeps an edit
    to it arriving on this surface with no code change at all.
    """

    @server.prompt(name="dex-query", title="Query dex")
    def dex_query() -> str:
        """The full procedure a dex session follows to answer from its instance."""
        return steering.procedure(template)


def _add_resources(server: MCPServer, roster: Roster) -> None:
    """Attach each instance's map files; an absent one is simply not offered.

    A young instance has neither, and a resource whose file is not there
    would answer every read with an error instead of being missing.
    """
    for name, instance in roster.instances.items():
        for relative, mime_type, purpose in _MAPS:
            path = instance.root / relative
            if not path.is_file():
                continue
            server.add_resource(
                FileResource(
                    uri=f"dex://{name}/{relative}",
                    name=f"{name}/{relative}",
                    description=f"{purpose}, for the {name} instance",
                    mime_type=mime_type,
                    path=path,
                )
            )
