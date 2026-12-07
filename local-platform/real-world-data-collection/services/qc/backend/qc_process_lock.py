"""Acquire an exclusive process lock until the caller closes the lock file."""

import errno
import os
import time


def lock_exclusive(stream, *, blocking=True):
    if os.name != "nt":
        import fcntl

        flags = fcntl.LOCK_EX if blocking else fcntl.LOCK_EX | fcntl.LOCK_NB
        fcntl.flock(stream.fileno(), flags)
        return

    import msvcrt

    # Windows can lock a byte beyond EOF, so no initialization write races
    # with another process that already owns byte zero.
    stream.seek(0)
    while True:
        try:
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            if not blocking:
                raise BlockingIOError(errno.EAGAIN, "lock held by another process") from exc
            time.sleep(0.1)
