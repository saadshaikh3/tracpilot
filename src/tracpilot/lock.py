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
from pathlib import Path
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


def _open(path: Path) -> IO[str]:
    """Lock a file and write this process's ID in it. Raises OSError if it's taken."""
    paths.ensure_private_dir(path.parent)
    handle = open(path, "a+", encoding="utf-8")  # noqa: SIM115
    try:
        _take(handle)
    except OSError:
        handle.close()
        raise
    handle.seek(0)
    handle.truncate()
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def _release(handle: IO[str]) -> None:
    handle.seek(0)
    handle.truncate()
    handle.close()  # frees the lock


def holder(path: Path) -> int | None:
    """The process that holds a lock now, or None."""
    if not path.exists():
        return None
    try:
        with open(path, "a+", encoding="utf-8") as handle:
            _take(handle)
        return None
    except OSError:
        text = path.read_text(encoding="utf-8").strip()
        return int(text) if text.isdigit() else None


@contextmanager
def marked(path: Path) -> Iterator[None]:
    """Note that this process is running, so that uninstall can stop it."""
    try:
        handle = _open(path)
    except OSError:  # another window has it
        yield
        return
    try:
        yield
    finally:
        _release(handle)


@contextmanager
def hold() -> Iterator[None]:
    """Hold the lock, or raise AlreadyRunning. A run may open the browser while it holds it."""
    global _holders, _file
    with _inside:
        if _holders == 0:
            try:
                handle = _open(paths.lock_file())
            except OSError:
                raise AlreadyRunning from None
            _file = handle
        _holders += 1
    try:
        yield
    finally:
        with _inside:
            _holders -= 1
            if _holders == 0 and _file:
                _release(_file)
                _file = None
