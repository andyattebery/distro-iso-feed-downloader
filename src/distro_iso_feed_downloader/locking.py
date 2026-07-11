"""A non-blocking lock on the (output dir, state dir) pair.

A second concurrent archive run has nothing to add and plenty to break: the two would race
on the same `.part` files, prune each other's in-flight downloads, and double-write state.
So the second one fails fast and says so.

The lock is held by the kernel and released when the process dies -- including when it is
killed, or the machine loses power. That is the whole reason to use flock rather than a pid
file: there is no stale lock to clean up, ever. The pid is written *inside* the file purely
so a human reading it knows who to look for; nothing reads it back.

Scope is the directory pair, not the program. A stateless one-off writing to a neutral
directory shares nothing with an archive run and may proceed alongside it.

Windows has no flock; msvcrt.locking is the equivalent. POSIX is the tested path.
"""

from __future__ import annotations

import contextlib
import logging
import os
from pathlib import Path
from types import TracebackType

log = logging.getLogger(__name__)


class LockHeld(Exception):
    """Another run owns this output directory."""


class DirLock:
    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / ".lock"
        self._fd: int | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            self._lock(fd)
        except OSError as e:
            existing = ""
            with contextlib.suppress(OSError):
                existing = os.pread(fd, 32, 0).decode(errors="replace").strip()
            os.close(fd)
            raise LockHeld(
                f"already running{f' (pid {existing})' if existing else ''}; exiting"
            ) from e

        os.ftruncate(fd, 0)
        os.pwrite(fd, f"{os.getpid()}\n".encode(), 0)
        self._fd = fd

    @staticmethod
    def _lock(fd: int) -> None:
        try:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except ImportError:  # pragma: no cover - Windows
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def release(self) -> None:
        if self._fd is None:
            return
        # Do not unlink the lock file: another process may already hold an fd on it, and
        # deleting the inode out from under it would let a third process take a *different*
        # inode's lock and think it had exclusivity.
        os.close(self._fd)
        self._fd = None

    def __enter__(self) -> DirLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.release()
