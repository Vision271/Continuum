"""Filesystem helpers shared by the atomic writers."""

from contextlib import contextmanager
import errno
import os
import time
from pathlib import Path

_ATTEMPTS = 3
_DELAYS = (0.02, 0.05)


@contextmanager
def file_lock(path: Path):
    """Nonblocking, crash-released lock. Keep the lock file in place between calls."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            yield False
        else:
            yield True


def replace_with_retry(source: Path, destination: Path) -> None:
    """os.replace, retried while a scanner or indexer briefly holds either file open.

    Windows answers MoveFileEx with ERROR_ACCESS_DENIED (5) or ERROR_SHARING_VIOLATION (32)
    whenever another process has a handle without delete sharing; those handles usually live
    for a few milliseconds. Other failures, and the same errors on POSIX, are raised at once.
    """
    for attempt in range(_ATTEMPTS):
        try:
            os.replace(source, destination)
            return
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32) or attempt == _ATTEMPTS - 1:
                raise
            time.sleep(_DELAYS[attempt])
