"""Keep the applicant's Trac login between runs (§1.5, decided 2026-12-22).

Trac's login cookie lasts only while the browser is open, and every new sign-in needs a one
time passcode from the applicant. With their agreement TracPilot keeps that cookie in the OS
keychain, never in a file, and puts it back at the start of the next run. Trac still decides
how long the login is good for: once Trac refuses it, it is deleted and the applicant signs
in again. The cookie's value is never logged or shown.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import urlparse

from tracpilot import secrets
from tracpilot.trac.selectors import BASE_URL

if TYPE_CHECKING:
    from playwright.sync_api import BrowserContext

KEY = secrets.SecretKey.TRAC_SESSION
_HOST = urlparse(BASE_URL).netloc
_FIELDS = ("name", "value", "domain", "path", "httpOnly", "secure", "sameSite")


@dataclass(frozen=True)
class SavedLogin:
    signed_in_at: datetime
    last_worked_at: datetime


def _read() -> dict | None:
    try:
        raw = secrets.get_long_secret(KEY)
        return json.loads(raw) if raw else None
    except (secrets.KeychainError, ValueError):
        return None


def info() -> SavedLogin | None:
    data = _read()
    try:
        return data and SavedLogin(
            datetime.fromisoformat(data["signed_in_at"]),
            datetime.fromisoformat(data["last_worked_at"]),
        )
    except (KeyError, TypeError, ValueError):
        return None


def save(context: BrowserContext, *, new_login: bool, now: datetime | None = None) -> bool:
    """Store the login cookie of a signed-in browser. False if it couldn't be stored."""
    now = now or datetime.now(UTC)
    previous = info()
    signed_in_at = now if new_login or previous is None else previous.signed_in_at
    try:
        cookies = [
            {k: c[k] for k in _FIELDS if k in c}
            for c in context.cookies(BASE_URL)
            # Only the cookies a browser drops when it closes; the profile keeps the rest.
            if c.get("expires", -1) == -1 and c["domain"].lstrip(".") == _HOST
        ]
        if not cookies:
            return False
        data = {
            "signed_in_at": signed_in_at.isoformat(),
            "last_worked_at": now.isoformat(),
            "cookies": cookies,
        }
        secrets.set_long_secret(KEY, json.dumps(data, separators=(",", ":")))
    except Exception:  # browser gone, or the keychain refused: sign in next time
        return False
    return True


def restore(context: BrowserContext) -> bool:
    """Put the saved login cookie back into the browser. False if there is none."""
    data = _read()
    if not data or not data.get("cookies"):
        return False
    try:
        context.add_cookies(data["cookies"])
    except Exception:  # (not shown: the message could quote the cookie)
        return False
    return True


def forget() -> None:
    try:
        secrets.delete_long_secret(KEY)
    except secrets.KeychainError:
        return


def ago(when: datetime, now: datetime | None = None) -> str:
    minutes = max(0, ((now or datetime.now(UTC)) - when).total_seconds() / 60)
    for size, unit in ((1440, "day"), (60, "hour"), (1, "minute")):
        if minutes >= size:
            n = int(minutes // size)
            return f"{n} {unit}{'' if n == 1 else 's'} ago"
    return "just now"
