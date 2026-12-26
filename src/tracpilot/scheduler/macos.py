"""A launchd agent. launchd runs a missed job when the Mac wakes."""

from __future__ import annotations

import os
import plistlib
from pathlib import Path
from typing import TYPE_CHECKING

from tracpilot import paths
from tracpilot.scheduler import check, run_tool

if TYPE_CHECKING:
    from tracpilot.config import Schedule

LABEL = "com.tracpilot.run"


def agent_file() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def agent(command: str, schedule: Schedule) -> dict:
    times = [t.split(":") for t in schedule.times]
    log = str(paths.log_dir() / "scheduled.log")
    out = {
        "Label": LABEL,
        "ProgramArguments": [command, "run", "--delay", str(schedule.random_offset_minutes)],
        "StartCalendarInterval": [{"Hour": int(h), "Minute": int(m)} for h, m in times],
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }
    if home := os.environ.get(paths.HOME_ENV):
        out["EnvironmentVariables"] = {paths.HOME_ENV: home}
    return out


def _domain() -> str:
    return f"gui/{os.getuid()}"


def install(command: str, schedule: Schedule) -> None:
    remove()
    file = agent_file()
    file.parent.mkdir(parents=True, exist_ok=True)
    paths.ensure_private_dir(paths.log_dir())
    file.write_bytes(plistlib.dumps(agent(command, schedule)))
    done = run_tool(["launchctl", "bootstrap", _domain(), str(file)])
    if done.returncode:
        file.unlink()
    check(done, "Adding the launchd agent")


def installed() -> bool:
    return agent_file().exists()


def remove() -> bool:
    run_tool(["launchctl", "bootout", f"{_domain()}/{LABEL}"])  # fails if it isn't loaded
    found = installed()
    agent_file().unlink(missing_ok=True)
    return found
