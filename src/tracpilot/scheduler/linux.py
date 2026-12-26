"""A systemd user timer, or a crontab line where systemd isn't available."""

from __future__ import annotations

import os
import shlex
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from tracpilot import paths
from tracpilot.scheduler import check, run_tool

if TYPE_CHECKING:
    from tracpilot.config import Schedule

UNIT = "tracpilot"
MARK = "# tracpilot"


def unit_dir() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "systemd" / "user"


def service(command: str) -> str:
    home = os.environ.get(paths.HOME_ENV)
    extra = f'Environment="{paths.HOME_ENV}={home}"\n' if home else ""
    quoted = '"' + command.replace("%", "%%") + '"'
    return (
        "[Unit]\nDescription=TracPilot: look for new NHS jobs\n\n"
        f"[Service]\nType=oneshot\n{extra}ExecStart={quoted} run\n"
    )


def timer(schedule: Schedule) -> str:
    times = "".join(f"OnCalendar=*-*-* {t}:00\n" for t in schedule.times)
    return (
        "[Unit]\nDescription=TracPilot schedule\n\n"
        f"[Timer]\n{times}RandomizedDelaySec={schedule.random_offset_minutes * 60}\n"
        f"Persistent={str(schedule.run_if_missed).lower()}\n\n"
        "[Install]\nWantedBy=timers.target\n"
    )


def cron_lines(command: str, schedule: Schedule) -> list[str]:
    home = os.environ.get(paths.HOME_ENV)
    extra = f"{paths.HOME_ENV}={shlex.quote(home)} " if home else ""
    log = shlex.quote(str(paths.log_dir() / "scheduled.log"))
    # cron turns a bare % into a new line.
    run = f"{extra}{shlex.quote(command)} run --delay {schedule.random_offset_minutes}"
    run = f"{run} >> {log} 2>&1".replace("%", r"\%")
    return [
        f"{int(minute)} {int(hour)} * * * {run} {MARK}"
        for hour, minute in (t.split(":") for t in schedule.times)
    ]


def _has_systemd() -> bool:
    return (
        shutil.which("systemctl") is not None
        and run_tool(["systemctl", "--user", "show-environment"]).returncode == 0
    )


def _crontab() -> list[str]:
    if not shutil.which("crontab"):
        return []
    done = run_tool(["crontab", "-l"])
    return done.stdout.splitlines() if done.returncode == 0 else []


def _set_crontab(lines: list[str]) -> None:
    text = "\n".join(lines) + "\n" if lines else ""
    check(run_tool(["crontab", "-"], input=text), "Changing the crontab")


def install(command: str, schedule: Schedule) -> None:
    remove()
    if not _has_systemd():
        paths.ensure_private_dir(paths.log_dir())
        _set_crontab(_crontab() + cron_lines(command, schedule))
        return
    folder = unit_dir()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{UNIT}.service").write_text(service(command), encoding="utf-8")
    (folder / f"{UNIT}.timer").write_text(timer(schedule), encoding="utf-8")
    check(run_tool(["systemctl", "--user", "daemon-reload"]), "Loading the timer")
    check(
        run_tool(["systemctl", "--user", "enable", "--now", f"{UNIT}.timer"]), "Starting the timer"
    )


def _ours() -> list[str]:
    return [line for line in _crontab() if line.endswith(MARK)]


def installed() -> bool:
    return (unit_dir() / f"{UNIT}.timer").exists() or bool(_ours())


def remove() -> bool:
    found = installed()
    files = [unit_dir() / f"{UNIT}.{kind}" for kind in ("timer", "service")]
    if any(f.exists() for f in files):
        run_tool(["systemctl", "--user", "disable", "--now", f"{UNIT}.timer"])
        for file in files:
            file.unlink(missing_ok=True)
        run_tool(["systemctl", "--user", "daemon-reload"])
    if _ours():
        _set_crontab([line for line in _crontab() if not line.endswith(MARK)])
    return found
