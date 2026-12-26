"""Windows Task Scheduler. The task runs as the current user, only while they are signed in,
because the keychain needs their session."""

from __future__ import annotations

import os
import tempfile
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING
from xml.sax.saxutils import escape

from tracpilot import paths
from tracpilot.scheduler import NAME, ScheduleError, check, run_tool

if TYPE_CHECKING:
    from tracpilot.config import Schedule


def task_xml(command: str, schedule: Schedule, user: str) -> str:
    delay = schedule.random_offset_minutes
    triggers = "".join(
        f"""
    <CalendarTrigger>
      <StartBoundary>{date.today().isoformat()}T{at}:00</StartBoundary>
      <Enabled>true</Enabled>{
            f'''
      <RandomDelay>PT{delay}M</RandomDelay>'''
            if delay
            else ""
        }
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>"""
        for at in schedule.times
    )
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Looks for new NHS jobs and prepares applications for you to review.</Description>
  </RegistrationInfo>
  <Triggers>{triggers}
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <StartWhenAvailable>{str(schedule.run_if_missed).lower()}</StartWhenAvailable>
    <ExecutionTimeLimit>PT8H</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(command)}</Command>
      <Arguments>run</Arguments>
    </Exec>
  </Actions>
</Task>
"""


def install(command: str, schedule: Schedule) -> None:
    if os.environ.get(paths.HOME_ENV):
        raise ScheduleError(
            f"{paths.HOME_ENV} is set, and scheduled runs wouldn't see it. Clear it and try again."
        )
    user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ['USERNAME']}".lstrip("\\")
    with tempfile.TemporaryDirectory() as folder:
        file = Path(folder) / "task.xml"
        file.write_text(task_xml(command, schedule, user), encoding="utf-16")
        done = run_tool(["schtasks", "/Create", "/TN", NAME, "/XML", str(file), "/F"])
    check(done, "Adding the scheduled task")


def installed() -> bool:
    if os.environ.get(paths.HOME_ENV):  # a separate setup never has one; leave the real one
        return False
    return run_tool(["schtasks", "/Query", "/TN", NAME]).returncode == 0


def remove() -> bool:
    if not installed():
        return False
    check(run_tool(["schtasks", "/Delete", "/TN", NAME, "/F"]), "Removing the scheduled task")
    return True
