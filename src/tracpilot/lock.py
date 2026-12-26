"""One TracPilot at a time: runs and anything else that uses the Trac browser (§6 step 1).

The operating system holds the lock and frees it when the process ends, even after a crash.
The file also holds the process ID, which uninstall uses to stop a run.
"""

from __future__ import annotations

import os
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import IO

from tracpilot import paths

_FAR = 1 << 30  # Windows blocks reading locked bytes, so lock one far past the process ID

_inside = threading.Lock()
_holders = 0
_file: IO[str] | None = None


class AlreadyRunning(RuntimeError):
    def __init__(self) -> None:
        super().__init__(
            "TracPilot is already working in another window or a scheduled run. Try again when it"
            " has finished."
        )


def _take(handle: IO[str]) -> None:
    if sys.platform == "win32":
        import msvcrt

        handle.seek(_FAR)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        handle.seek(0)
    else:
        import fcntl

        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextmanager
def hold() -> Iterator[None]:
    """Hold the lock, or raise AlreadyRunning. A run may open the browser while it holds it."""
    global _holders, _file
    with _inside:
        if _holders == 0:
            path = paths.lock_file()
            paths.ensure_private_dir(path.parent)
            handle = open(path, "a+", encoding="utf-8")  # noqa: SIM115
            try:
                _take(handle)
            except OSError:
                handle.close()
                raise AlreadyRunning from None
            handle.seek(0)
            handle.truncate()
            handle.write(str(os.getpid()))
            handle.flush()
            _file = handle
        _holders += 1
    try:
        yield
    finally:
        with _inside:
            _holders -= 1
            if _holders == 0 and _file:
                _file.seek(0)
                _file.truncate()
                _file.close()  # frees the lock
                _file = None
