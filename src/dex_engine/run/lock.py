"""One pass at a time in an instance: an exclusive lock its process holds.

The lock is the kernel's (``flock``), on the instance's own directory, so it
goes with the process however the process dies and nothing anyone empties
can let a second pass in. ``cache/run.lock`` only says who holds it.
"""

import contextlib
import fcntl
import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Self

from dex_engine import atomic

__all__ = ["LOCK_FILE", "Holder", "LockHeldError", "PassLock"]

LOCK_FILE = "cache/run.lock"


@dataclass(frozen=True, slots=True, kw_only=True)
class Holder:
    """The pass that holds the lock: when it started, and what it is doing now."""

    since: datetime
    doing: str


class LockHeldError(RuntimeError):
    """Another pass is working in this instance.

    ``holder`` is ``None`` when what that pass said of itself is missing or
    can't be read.
    """

    def __init__(self, holder: Holder | None) -> None:
        """Say who holds the lock, as far as it can be read."""
        super().__init__(
            "another pass is working in this instance"
            if holder is None
            else f"another pass has been working in this instance since "
            f"{holder.since.isoformat()}: {holder.doing}"
        )
        self.holder = holder


class PassLock:
    """The lock, held from :meth:`take` until :meth:`release` or the process's end."""

    def __init__(self, root: Path, fd: int, since: datetime) -> None:
        """Hold the locked directory ``fd``; callers use :meth:`take`."""
        self._path = root / LOCK_FILE
        self._fd: int | None = fd
        self._since = since

    @classmethod
    def take(cls, root: Path, *, now: datetime, doing: str) -> Self:
        """Take the lock on the instance at ``root``, or say at once who has it.

        Args:
            root: The instance's root.
            now: When the pass started, with its timezone.
            doing: What the pass is doing first.

        Raises:
            LockHeldError: Another pass holds it.
        """
        fd = os.open(root, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise LockHeldError(_read_holder(root / LOCK_FILE)) from None
        lock = cls(root, fd, now)
        lock.doing(doing)
        return lock

    def doing(self, what: str) -> None:
        """Say what the pass is doing now, for a second caller to read.

        Best effort: a pass that can't say it still holds the lock.
        """
        if self._fd is None:
            raise ValueError("the lock was released")
        text = json.dumps({"since": self._since.isoformat(), "doing": what})
        with contextlib.suppress(OSError):
            self._path.parent.mkdir(exist_ok=True)
            atomic.write_text(self._path, text + "\n")

    def release(self) -> None:
        """Let the next pass in; releasing twice does nothing."""
        if self._fd is None:
            return
        # While the lock is still held: after it, the file is the next pass's.
        with contextlib.suppress(OSError):
            self._path.unlink(missing_ok=True)
        os.close(self._fd)
        self._fd = None

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()


def _read_holder(path: Path) -> Holder | None:
    try:
        said = json.loads(path.read_text(encoding="utf-8"))
        return Holder(since=datetime.fromisoformat(said["since"]), doing=str(said["doing"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
