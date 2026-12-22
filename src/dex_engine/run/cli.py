"""dex-run: the code's part of a run, ending with the jobs it leaves for the session.

``bin/dex run`` brings the instance up to date, takes in what was captured,
fetches what is owed, and prints either that nothing is left or a list of
the jobs that need reading and deciding. ``--done`` is how a session comes
back from that list: its work is committed, each job is checked, and the
same pass is made again. ``--check`` has the health check run now and be
judged, whenever the last one was.

The report goes to stdout. Progress goes to stderr, a line as each step
begins.
"""

import argparse
import datetime
import functools
import signal
import sys
from pathlib import Path
from types import FrameType
from typing import NoReturn

from dex_engine import inbox
from dex_engine.enrich import build_context
from dex_engine.gitread import git_output
from dex_engine.pipeline import issues
from dex_engine.pipeline.types import Instance
from dex_engine.run.git import Git
from dex_engine.run.run_pass import Seams, run_pass
from dex_engine.sync import default_channel, run_sync
from dex_engine.version import engine_version

__all__ = ["build_parser", "main"]

_STOPPED_BY = (signal.SIGTERM, signal.SIGHUP)


def build_parser() -> argparse.ArgumentParser:
    """The argparse tree: dex-run [--done] [--check]."""
    parser = argparse.ArgumentParser(
        prog="dex-run",
        description="Do the code's part of a run in the instance at cwd: sync, pull, take in "
        "captures, fetch their sources, compile the map, check its health when due, commit and "
        "push. Prints the jobs that need a session, or that nothing is left.",
    )
    parser.add_argument(
        "--done",
        action="store_true",
        help="the session has worked the list the last pass printed: commit everything in the "
        "tree as its work, check each job, and make the pass again",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="run the health check now, and list it as a job whatever it finds",
    )
    parser.add_argument(
        "--previous-pin",
        default=None,
        help="internal: set by the re-exec after a pin bump so the report shows the transition",
    )
    return parser


def _not_an_instance(root: Path) -> str | None:
    """Why ``root`` is not an instance's root, or ``None`` when it is one.

    The run commits and pushes the repository it is in, so a directory
    inside some other repository must never pass for an instance.
    """
    if not (root / "bin" / "dex").is_file() or not (root / "state").is_dir():
        return f"{root} is not an instance's root, which holds bin/dex and state/"
    # Empty at the top of a repository, and no answer at all outside one.
    inside = git_output(root, ["rev-parse", "--show-prefix"])
    if inside is None or inside.strip("\n"):
        return f"{root} is not the top of a git repository, and an instance is one of its own"
    return None


def _stop(signum: int, _frame: FrameType | None) -> NoReturn:
    """End the pass where it is, from inside whatever it is doing.

    Raised rather than left to the signal's default, so a git the pass
    started is stopped with it. Once only: a second signal must not cut that
    short.
    """
    for one in _STOPPED_BY:
        signal.signal(one, signal.SIG_IGN)
    sys.exit(128 + signum)


def _say(line: str) -> None:
    sys.stderr.write(line + "\n")
    sys.stderr.flush()


def _silent(_line: str) -> None:
    """Drop a line the pass reports in its own words."""


def _seams(instance: Instance, args: argparse.Namespace) -> Seams:
    def now() -> datetime.datetime:
        return datetime.datetime.now(datetime.UTC)

    github = inbox.default_seams()
    return Seams(
        git=Git(instance.root),
        sync=functools.partial(
            run_sync,
            instance,
            running_version=engine_version(),
            today=datetime.date.today,
            now=now,
            channel=default_channel(),
            echo=_say,
            previous_pin=args.previous_pin,
            # Never `--done`: by then the session's work is committed and its
            # return remembered, and the tree holds a new pin that is not its.
            resume=("dex-run", *(["--check"] if args.check else [])),
        ),
        github=inbox.GithubSeams(
            api=github.api,
            download=github.download,
            git=github.git,
            token=github.token,
            echo=_silent,
        ),
        context=functools.partial(build_context, instance, command="run"),
        now=now,
        today=datetime.date.today,
        engine_version=engine_version(),
        gh=issues.gh_runner,
        say=_say,
    )


def main(argv: list[str] | None = None) -> None:
    """Parse, build the seams, make one pass over the instance at cwd, print its report."""
    args = build_parser().parse_args(argv)
    instance = Instance(root=Path.cwd())
    refusal = _not_an_instance(instance.root)
    if refusal is not None:
        sys.exit(f"dex-run: {refusal}")
    for one in _STOPPED_BY:
        signal.signal(one, _stop)
    result = run_pass(instance, _seams(instance, args), asked_to_check=args.check, back=args.done)
    if result is None:
        return
    sys.stdout.write(result.report)
    if result.exit_code:
        sys.exit(result.exit_code)


if __name__ == "__main__":
    main()
