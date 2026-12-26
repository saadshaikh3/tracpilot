"""Run TracPilot at set times with the operating system's own scheduler (§11.3)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tracpilot.config import Schedule

NAME = "TracPilot"


class ScheduleError(RuntimeError):
    """The schedule couldn't be changed; the message says why."""


def command() -> str:
    """The full path of the ``tracpilot`` program that is running now."""
    name = "tracpilot.exe" if sys.platform == "win32" else "tracpilot"
    beside = Path(sys.executable).with_name(name)
    found = str(beside) if beside.exists() else shutil.which("tracpilot")
    if not found:
        raise ScheduleError("Couldn't find the `tracpilot` program. Reinstall TracPilot.")
    return str(Path(found).absolute())


def run_tool(args: list[str], **extra: Any) -> subprocess.CompletedProcess[str]:
    """Run one of the system's own tools."""
    try:
        return subprocess.run(
            args, capture_output=True, text=True, errors="replace", timeout=60, **extra
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScheduleError(f"{args[0]} didn't run ({type(exc).__name__}).") from None


def check(done: subprocess.CompletedProcess[str], what: str) -> None:
    if done.returncode:
        said = " ".join((done.stderr or done.stdout or "").split())[:300]
        raise ScheduleError(f"{what} failed: {said or f'exit code {done.returncode}'}")


def _system() -> Any:
    if sys.platform == "win32":
        from tracpilot.scheduler import windows as system
    elif sys.platform == "darwin":
        from tracpilot.scheduler import macos as system
    else:
        from tracpilot.scheduler import linux as system
    return system


def install(schedule: Schedule) -> None:
    """Install the schedule, replacing an earlier one."""
    _system().install(command(), schedule)


def remove() -> bool:
    """Remove the schedule. Returns False if there was none."""
    return _system().remove()


def installed() -> bool:
    return _system().installed()


def next_run(schedule: Schedule, now: datetime | None = None) -> datetime:
    now = now or datetime.now()
    times = [datetime.strptime(t, "%H:%M").time() for t in schedule.times]
    today = [datetime.combine(now.date(), t) for t in times]
    return min(t if t > now else t + timedelta(days=1) for t in today)
