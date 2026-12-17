"""dex-serve: serve one or more instances to MCP clients, over stdio or for launchd.

Thin by design: parse the instance roots, build the roster, build the
server, then speak stdio, or HTTP on the socket launchd holds. Zero business
logic lives here.
"""

import argparse
import sys
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

from . import http
from .roster import build_roster, instance_root
from .server import build_server

__all__ = ["build_parser", "main"]

_Value = TypeVar("_Value")


def build_parser() -> argparse.ArgumentParser:
    """The argparse tree: dex-serve --instance PATH […] [--launchd --anchor PATH]."""
    parser = argparse.ArgumentParser(
        prog="dex-serve",
        description="Serve dex instances to MCP clients: mechanical text search, item "
        "reads, wiki reads, and capture into an instance's inbox. The judgment stays "
        "with the caller. Speaks stdio, or HTTP when launchd starts it.",
    )
    parser.add_argument(
        "--instance",
        dest="instances",
        action="append",
        required=True,
        metavar="PATH",
        type=Path,
        help="an instance root to serve; repeat for each one (its directory "
        "name is what results are tagged with, and it namespaces their ids)",
    )
    parser.add_argument(
        "--launchd",
        action="store_true",
        help="serve HTTP on the socket launchd hands over, and exit once idle or "
        "once the anchor's pin moves (needs --anchor)",
    )
    parser.add_argument(
        "--anchor",
        metavar="PATH",
        type=Path,
        help="with --launchd: the instance root whose engine pin this server runs at",
    )
    return parser


def main(argv: list[str] | None = None) -> None:
    """Parse, build the roster, then serve: over stdio, or for launchd until the server exits."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.launchd and args.anchor is None:
        parser.error("--launchd needs --anchor PATH: the instance whose pin the server runs at")
    if args.anchor is not None and not args.launchd:
        parser.error("--anchor applies only with --launchd")
    roster = _checked(lambda: build_roster(args.instances))
    if not args.launchd:
        build_server(roster).run(transport="stdio")
        return
    anchor = _checked(lambda: instance_root(args.anchor))
    sock = _checked(http.launchd_socket)
    http.serve(build_server(roster), sock, anchor=anchor, served=list(roster.instances))


def _checked(step: Callable[[], _Value]) -> _Value:
    """One step before serving; a refusal ends the process with its reason."""
    try:
        return step()
    except (OSError, ValueError) as e:
        sys.exit(f"dex-serve: {e}")


if __name__ == "__main__":
    main()
