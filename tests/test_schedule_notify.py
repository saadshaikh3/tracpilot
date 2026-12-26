"""Scheduling and notifications. Nothing is installed or shown on this computer."""

from __future__ import annotations

import plistlib
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import ClassVar

import pytest
from typer.testing import CliRunner

from tracpilot import notify, paths, scheduler, secrets
from tracpilot.cli import app
from tracpilot.config import EmailDigest, Schedule, Settings
from tracpilot.scheduler import linux, macos, windows

PLAN = Schedule(times=["07:30", "19:30"], random_offset_minutes=20)


def test_next_run() -> None:
    assert scheduler.next_run(PLAN, datetime(2026, 12, 26, 8)) == datetime(2026, 12, 26, 19, 30)
    assert scheduler.next_run(PLAN, datetime(2026, 12, 31, 20)) == datetime(2027, 1, 1, 7, 30)


@pytest.mark.skipif(sys.platform != "win32", reason="needs Task Scheduler")
def test_windows_accepts_the_task(tmp_path: Path) -> None:
    """Task Scheduler reads the definition; it is never registered."""
    file = tmp_path / "task.xml"
    file.write_text(windows.task_xml(r"C:\A & B\tracpilot.exe", PLAN, r"PC\me"), "utf-8")
    script = (
        "$s = New-Object -ComObject Schedule.Service; $s.Connect(); $t = $s.NewTask(0);"
        f"$t.XmlText = [IO.File]::ReadAllText('{file}');"
        "$t.Triggers.Count; $t.Triggers.Item(1).RandomDelay; $t.Actions.Item(1).Path;"
        "$t.Actions.Item(1).Arguments; $t.Settings.StartWhenAvailable; $t.Principal.LogonType"
    )
    done = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True
    )
    assert done.stdout.split("\n")[:6] == [
        "2", "PT20M", r"C:\A & B\tracpilot.exe", "run", "True", "3",
    ], done.stderr  # fmt: skip


def test_windows_refuses_a_temporary_home() -> None:
    with pytest.raises(scheduler.ScheduleError, match=paths.HOME_ENV):
        windows.install("tracpilot.exe", PLAN)


def test_mac_agent() -> None:
    agent = plistlib.loads(plistlib.dumps(macos.agent("/bin/tracpilot", PLAN)))
    assert agent["ProgramArguments"] == ["/bin/tracpilot", "run", "--delay", "20"]
    assert agent["StartCalendarInterval"][1] == {"Hour": 19, "Minute": 30}


def test_linux_timer_and_cron(monkeypatch) -> None:
    text = linux.timer(PLAN)
    assert "OnCalendar=*-*-* 07:30:00" in text and "Persistent=true" in text
    assert "RandomizedDelaySec=1200" in text
    monkeypatch.setenv("TRACPILOT_HOME", "/x y")
    assert 'ExecStart="/a b/tracpilot" run' in linux.service("/a b/tracpilot")
    line = linux.cron_lines("/a b/tracpilot", PLAN)[0]
    assert line.startswith("30 7 * * * TRACPILOT_HOME='/x y' '/a b/tracpilot' run --delay 20 >>")

    table = ["0 1 * * * backup"]
    monkeypatch.setattr(linux, "_has_systemd", lambda: False)
    monkeypatch.setattr(linux, "_crontab", lambda: list(table))
    monkeypatch.setattr(linux, "_set_crontab", lambda lines: table.__setitem__(slice(None), lines))
    linux.install("/bin/tracpilot", PLAN)
    linux.install("/bin/tracpilot", PLAN)
    assert len(table) == 3 and linux.installed()
    assert linux.remove() and table == ["0 1 * * * backup"]


def test_schedule_command(data_dir: Path, monkeypatch) -> None:
    run = CliRunner().invoke
    run(app, ["setup", "--only", "data", "--data-dir", str(data_dir), "--yes"])
    there: list[Schedule] = []
    monkeypatch.setattr(scheduler, "install", there.append)
    monkeypatch.setattr(scheduler, "installed", lambda: bool(there))
    monkeypatch.setattr(scheduler, "remove", lambda: bool(there and there.pop()))
    assert "not scheduled" in run(app, ["schedule", "show"]).output
    assert "every day at" in run(app, ["schedule", "on"]).output
    assert "not scheduled" in run(app, ["schedule", "off"]).output
    assert "There was no schedule" in run(app, ["schedule", "off"]).output


def test_desktop_text_is_never_part_of_the_command() -> None:
    seen = {}

    def fake(command, **options):
        seen.update(command=command, **options)
        return subprocess.CompletedProcess(command, 0)

    nasty = "'; Remove-Item x; '"
    if notify.desktop_command() is None:
        pytest.skip("no notifications here")
    assert notify.desktop("Title", nasty, fake)
    assert seen["env"]["TRACPILOT_TEXT"] == nasty
    if not sys.platform.startswith("linux"):
        assert nasty not in " ".join(seen["command"])

    def broken(*_a, **_k):
        raise OSError

    assert not notify.desktop("Title", "x", broken)


class Server:
    log: ClassVar[list] = []

    def __init__(self, host, port, timeout) -> None:
        self.log.append((host, port))

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return None

    def starttls(self, context) -> None:
        self.log.append("tls")

    def login(self, user, password) -> None:
        self.log.append(("login", user, password))

    def send_message(self, message) -> None:
        self.log.append(message)


def test_email_uses_the_keychain_password_after_tls() -> None:
    secrets.set_secret(secrets.SecretKey.SMTP_PASSWORD, "pw")
    where = EmailDigest(
        host="smtp.example.com", username="me", from_address="a@x.org", to_address="b@x.org"
    )
    notify.email(where, "TracPilot:\nsuccess", "2 drafts", Server)
    assert Server.log[1:3] == ["tls", ("login", "me", "pw")]
    message = Server.log[3]
    assert message["Subject"] == "TracPilot: success" and "2 drafts" in message.get_content()


def test_a_failed_email_is_reported_not_raised(monkeypatch) -> None:
    def refuse(*_a, **_k):
        raise ConnectionRefusedError

    settings = Settings()
    settings.notifications.desktop = False
    assert notify.report(settings, "t", "s", "f") == []
    settings.notifications.email = EmailDigest(
        host="h", username="me", from_address="a@x.org", to_address="b@x.org"
    )
    monkeypatch.setattr(notify, "email", refuse)
    assert notify.report(settings, "t", "s", "f") == [
        "The email couldn't be sent (ConnectionRefusedError)."
    ]
