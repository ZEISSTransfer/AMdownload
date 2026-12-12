"""Windows byte-range locks shared by all sessions using this installation."""

from contextlib import contextmanager
import errno
import msvcrt
from pathlib import Path
import time

from project_paths import scoped


class LockBusyError(RuntimeError):
    pass


@contextmanager
def workspace_lock(root: Path, name: str, *, wait=False):
    path = scoped(root / "state" / name, root / "state", root=root)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Lock byte zero (Windows permits locking beyond EOF). Keep the same file
    # across releases. Replacing it would let contenders lock different files.
    with path.open("a+b") as handle:
        handle.seek(0)
        while True:
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                break
            except OSError as error:
                if error.errno not in (errno.EACCES, errno.EDEADLK, errno.EAGAIN):
                    raise
                if not wait:
                    raise LockBusyError(name) from None
                time.sleep(0.1)
        yield  # Closing the non-inheritable handle releases the lock, also on process exit.
