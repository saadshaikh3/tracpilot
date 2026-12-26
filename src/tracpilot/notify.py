"""Tell the applicant what a run did: a desktop notification and, if set up, an email."""

from __future__ import annotations

import os
import shutil
import smtplib
import subprocess
import sys
from collections.abc import Callable
from email.message import EmailMessage
from typing import TYPE_CHECKING

from tracpilot import secrets

if TYPE_CHECKING:
    from tracpilot.config import EmailDigest, Settings

# The text is passed in the environment, never as part of the command.
_WINDOWS = """
$ErrorActionPreference = 'Stop'
[void][Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]
[void][Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom,ContentType=WindowsRuntime]
$kind = [Windows.UI.Notifications.ToastTemplateType]::ToastText02
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent($kind)
$lines = $xml.GetElementsByTagName('text')
[void]$lines.Item(0).AppendChild($xml.CreateTextNode($env:TRACPILOT_TITLE))
[void]$lines.Item(1).AppendChild($xml.CreateTextNode($env:TRACPILOT_TEXT))
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe'
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show($toast)
"""
_MAC = (
    'display notification (system attribute "TRACPILOT_TEXT")'
    ' with title (system attribute "TRACPILOT_TITLE")'
)


def desktop_command() -> list[str] | None:
    if sys.platform == "win32":
        exe = shutil.which("powershell")
        return [exe, "-NoProfile", "-NonInteractive", "-Command", _WINDOWS] if exe else None
    if sys.platform == "darwin":
        return ["osascript", "-e", _MAC]
    exe = shutil.which("notify-send")
    return [exe, "--app-name=TracPilot"] if exe else None


def desktop(title: str, text: str, run: Callable = subprocess.run) -> bool:
    """Show a notification. Returns whether it worked; a run never fails because of it."""
    command = desktop_command()
    if command is None:
        return False
    if sys.platform.startswith("linux"):
        command += ["--", title, text]
    env = os.environ | {"TRACPILOT_TITLE": title, "TRACPILOT_TEXT": text}
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    try:
        done = run(command, env=env, capture_output=True, timeout=20, creationflags=flags)
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def email(settings: EmailDigest, subject: str, text: str, smtp: Callable = smtplib.SMTP) -> None:
    """Send the digest through the applicant's own mail server. Raises OSError or
    smtplib.SMTPException if it can't be sent."""
    password = secrets.get_secret(secrets.SecretKey.SMTP_PASSWORD)
    message = EmailMessage()
    message["Subject"] = " ".join(subject.split())
    message["From"], message["To"] = settings.from_address, settings.to_address
    message.set_content(text)
    if not settings.use_starttls and settings.port == 465:
        smtp = smtplib.SMTP_SSL if smtp is smtplib.SMTP else smtp
    with smtp(settings.host, settings.port, timeout=30) as server:
        if settings.use_starttls:
            import ssl

            server.starttls(context=ssl.create_default_context())
        if password:
            server.login(settings.username, password)
        server.send_message(message)


def report(settings: Settings, title: str, short: str, full: str) -> list[str]:
    """Send whatever is turned on. Returns what couldn't be sent."""
    failed = []
    if settings.notifications.desktop and not desktop(title, short):
        failed.append("The desktop notification couldn't be shown.")
    if settings.notifications.email:
        try:
            email(settings.notifications.email, title, full)
        except (OSError, smtplib.SMTPException, secrets.KeychainError) as exc:
            failed.append(f"The email couldn't be sent ({type(exc).__name__}).")
    return failed
