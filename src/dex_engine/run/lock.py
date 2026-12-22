"""One pass at a time in an instance: an exclusive lock its process holds.

The lock is the kernel's (``flock``), so it goes with the process however
the process dies, and a file left behind stops nobody. The file is never
replaced or removed: a lock is on the file itself, and a second one under
the same name would let a second pass in.
"""

import fcntl
import json
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import TracebackType
from typing import Self

__all__ = ["LOCK_FILE", "Holder", "LockHeldError", "PassLock"]

LOCK_FILE = "run.lock"


@dataclass(frozen=True, slots=True, kw_only=True)
class Holder:
    """The pass that holds the lock: when it started, and what it is doing now."""

    since: datetime
    doing: str


class LockHeldError(RuntimeError):
    """Another pass is working in this instance.

    ``holder`` is ``None`` when that pass has taken the lock and not yet
    said who it is.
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

    def __init__(self, fd: int, since: datetime) -> None:
        """Hold the locked file ``fd``; callers use :meth:`take`."""
        self._fd: int | None = fd
        self._since = since

    @classmethod
    def take(cls, cache_dir: Path, *, now: datetime, doing: str) -> Self:
        """Take the instance's lock, or say at once who has it.

        Args:
            cache_dir: The instance's ``cache/``, created if it is missing.
            now: When the pass started, with its timezone.
            doing: What the pass is doing first.

        Raises:
            LockHeldError: Another pass holds it.
        """
        cache_dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(cache_dir / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = _read_holder(fd)
            os.close(fd)
            raise LockHeldError(holder) from None
        lock = cls(fd, now)
        lock.doing(doing)
        return lock

    def doing(self, what: str) -> None:
        """Say what the pass is doing now, for a second caller to read."""
        if self._fd is None:
            raise ValueError("the lock was released")
        line = json.dumps({"since": self._since.isoformat(), "doing": what}).encode() + b"\n"
        # One write, then the cut: a reader takes the first line, so it never
        # meets half of one.
        os.pwrite(self._fd, line, 0)
        os.ftruncate(self._fd, len(line))

    def release(self) -> None:
        """Let the next pass in; releasing twice does nothing."""
        if self._fd is None:
            return
        os.ftruncate(self._fd, 0)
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


_HOLDER_BYTES = 65536


def _read_holder(fd: int) -> Holder | None:
    line = os.pread(fd, _HOLDER_BYTES, 0).partition(b"\n")[0]
    try:
        said = json.loads(line)
        return Holder(since=datetime.fromisoformat(said["since"]), doing=str(said["doing"]))
    except (ValueError, KeyError, TypeError):
        return None
