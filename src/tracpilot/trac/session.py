"""Browser session for Trac: persistent context, pacing, block detection and evidence.

TracPilot drives an ordinary Chromium with a persistent profile, so the session survives
between runs, so a security check the applicant completed and the Trac login carry over
for as long as Trac allows. It never disguises itself (no user-agent spoofing, no stealth
patches) and never tries to solve or get around a security check. In a visible run it waits
for the applicant to complete the check in the open window; otherwise it stops, saves a
screenshot and the page HTML, and tells the applicant to run ``tracpilot login --headed``.
"""

from __future__ import annotations

import html as html_lib
import random
import re
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

from tracpilot import paths
from tracpilot.db import SessionEvent
from tracpilot.trac import selectors as sel

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from playwright.sync_api import BrowserContext, Locator, Page

    from tracpilot.config import Settings


class BlockKind(StrEnum):
    SECURITY_CHECK = "security_check"  # CAPTCHA / Cloudflare / Turnstile
    MFA = "mfa"
    UNUSUAL_ACTIVITY = "unusual_activity"


BLOCK_ADVICE = {
    BlockKind.SECURITY_CHECK: "Trac is showing a security check (CAPTCHA).",
    BlockKind.MFA: "Trac is asking for a verification code.",
    BlockKind.UNUSUAL_ACTIVITY: "Trac reported unusual activity or blocked access.",
}


@dataclass
class BlockDetected(Exception):
    kind: BlockKind
    url: str
    evidence_dir: Path | None = None

    def __str__(self) -> str:
        where = f" Screenshot and page saved in {self.evidence_dir}." if self.evidence_dir else ""
        return (
            f"{BLOCK_ADVICE[self.kind]} TracPilot stopped and did not try to get past it."
            f" Run `tracpilot login --headed` and complete it yourself.{where}"
        )


# --------------------------------------------------------------------------- detection

_TAG = re.compile(r"<(script|style)\b.*?</\1>|<[^>]+>", re.IGNORECASE | re.DOTALL)
_SPACE = re.compile(r"\s+")


def visible_text(html: str) -> str:
    """Rough visible text of an HTML page (for detection, not display)."""
    return _SPACE.sub(" ", html_lib.unescape(_TAG.sub(" ", html))).strip()


def _without_allowed_forms(lowered_html: str) -> str:
    """Drop forms whose CAPTCHA is part of a normal page (see CAPTCHA_ALLOWED_FORM_IDS)."""
    for form_id in sel.CAPTCHA_ALLOWED_FORM_IDS:
        pattern = rf"<form\b[^>]*\bid\s*=\s*['\"]?{re.escape(form_id.lower())}['\"\s>].*?</form>"
        lowered_html = re.sub(pattern, "", lowered_html, flags=re.DOTALL)
    return lowered_html


def _has_class(lowered_html: str, name: str) -> bool:
    """True if an element has exactly this class (not e.g. "g-recaptcha-bubble-arrow")."""
    token = rf"(?<![\w-]){re.escape(name)}(?![\w-])"
    return re.search(rf"\bclass\s*=\s*(['\"])[^'\"]*{token}[^'\"]*\1", lowered_html) is not None


def detect_block(
    html: str,
    title: str = "",
    status: int | None = None,
    text: str | None = None,
) -> BlockKind | None:
    """Classify a loaded page as a block page, or return None if it looks normal."""
    lowered_html = html.lower()
    lowered_title = title.strip().lower()
    lowered_text = (text if text is not None else visible_text(html)).lower()

    if any(lowered_title.startswith(t) for t in sel.SECURITY_CHECK_TITLES):
        return BlockKind.SECURITY_CHECK
    if any(m.lower() in lowered_html for m in sel.SECURITY_CHECK_HTML_MARKERS):
        return BlockKind.SECURITY_CHECK
    widget_html = _without_allowed_forms(lowered_html)
    if any(_has_class(widget_html, m.lower()) for m in sel.CAPTCHA_WIDGET_MARKERS):
        return BlockKind.SECURITY_CHECK
    if any(m in lowered_text for m in sel.SECURITY_CHECK_TEXT_MARKERS):
        return BlockKind.SECURITY_CHECK
    if status == 429 or any(m in lowered_text for m in sel.UNUSUAL_ACTIVITY_TEXT_MARKERS):
        return BlockKind.UNUSUAL_ACTIVITY
    if any(m in lowered_text for m in sel.MFA_TEXT_MARKERS):
        return BlockKind.MFA
    return None


_PASSWORD_VALUE = re.compile(
    r"(<input\b[^>]*\btype\s*=\s*['\"]?password['\"]?[^>]*?\bvalue\s*=\s*)(['\"]).*?\2",
    re.IGNORECASE | re.DOTALL,
)


def strip_password_values(html: str) -> str:
    """Blank any value attribute on password inputs before HTML is written to disk."""
    return _PASSWORD_VALUE.sub(r"\1\2\2", html)


# --------------------------------------------------------------------------- browser


def mask_locators(page: Page) -> list[Locator]:
    masks = [page.locator(css) for css in sel.MASK_CSS]
    masks.append(page.get_by_label(sel.MASK_LABEL_PATTERN))
    return masks


def save_evidence(page: Page, folder: Path, name: str) -> Path:
    """Save a masked screenshot, the page HTML and its URL. Returns the folder."""
    folder.mkdir(parents=True, exist_ok=True)
    # A screenshot failure must not hide the original problem.
    with suppress(Exception):
        page.screenshot(path=str(folder / f"{name}.png"), full_page=True, mask=mask_locators(page))
    (folder / f"{name}.html").write_text(strip_password_values(page.content()), encoding="utf-8")
    (folder / f"{name}.url.txt").write_text(page.url + "\n", encoding="utf-8")
    return folder


def classify(page: Page, status: int | None = None) -> BlockKind | None:
    try:
        text = page.inner_text("body", timeout=5000)
    except Exception:
        text = None
    return detect_block(page.content(), page.title(), status, text)


# Blocks the applicant can clear in the open window. "Unusual activity" never waits.
WAITABLE: frozenset[BlockKind] = frozenset({BlockKind.SECURITY_CHECK, BlockKind.MFA})


def wait_seconds_for(settings: Settings, headed: bool) -> int:
    """How long a run should wait for the applicant: only when they can see the window."""
    return settings.trac_browser.security_check_wait_minutes * 60 if headed else 0


def wait_for_applicant(
    page: Page,
    timeout_seconds: float,
    poll_seconds: float = 5.0,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Poll until the page is no longer a block page (the applicant completed it).

    TracPilot only watches: it never clicks, types or interacts with the check.
    """
    deadline = clock() + timeout_seconds
    while clock() < deadline:
        page.wait_for_timeout(int(poll_seconds * 1000))
        if page.is_closed():
            return False
        if classify(page) is None:
            return True
    return False


def check_page(
    page: Page,
    status: int | None = None,
    *,
    wait_seconds: float = 0,
    notify: Callable[[str], None] | None = None,
    on_event: Callable[[SessionEvent], None] | None = None,
) -> None:
    """Make sure ``page`` isn't a block page.

    With ``wait_seconds`` > 0 (visible runs), a security check or MFA prompt pauses the run
    while the applicant completes it in the open window. Otherwise, or if they don't
    complete it in time, evidence is saved and :class:`BlockDetected` is raised.
    """
    kind = classify(page, status)
    if kind is None:
        return
    emit = on_event or (lambda _e: None)
    if kind in WAITABLE and wait_seconds > 0:
        emit(SessionEvent.SECURITY_CHECK_SHOWN)
        minutes = max(1, round(wait_seconds / 60))
        if notify:
            notify(
                f"{BLOCK_ADVICE[kind]} Please complete it in the TracPilot browser window."
                f" Waiting up to {minutes} minutes."
            )
        if wait_for_applicant(page, wait_seconds):
            emit(SessionEvent.SECURITY_CHECK_CLEARED)
            return
        emit(SessionEvent.SECURITY_CHECK_TIMEOUT)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = save_evidence(page, paths.log_dir() / "blocks" / stamp, kind.value)
    raise BlockDetected(kind, page.url, folder)


def polite_pause(min_seconds: float = 2.0, max_seconds: float = 6.0) -> None:
    """Randomised human-paced delay between page actions (§1.4)."""
    time.sleep(random.uniform(min_seconds, max_seconds))


@contextmanager
def open_context(headed: bool = False) -> Iterator[BrowserContext]:
    """Open the persistent Chromium profile. One context at a time (the profile is locked)."""
    from playwright.sync_api import sync_playwright

    profile = paths.ensure_private_dir(paths.browser_profile_dir())
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(profile),
            headless=not headed,
            # A visible window opens maximised and the page fills it, so nothing (such as a
            # cookie banner at the bottom) ends up below the edge of a small screen.
            viewport=None if headed else {"width": 1280, "height": 900},
            no_viewport=headed,
            args=["--start-maximized"] if headed else [],
            locale="en-GB",
            timezone_id="Europe/London",
        )
        try:
            yield context
        finally:
            context.close()


def first_page(context: BrowserContext) -> Page:
    return context.pages[0] if context.pages else context.new_page()


def wait_until_closed(context: BrowserContext, poll_ms: int = 500) -> None:
    """Block until the applicant closes every browser window."""
    closed = {"done": False}
    context.on("close", lambda _ctx: closed.update(done=True))
    while not closed["done"]:
        pages = [p for p in context.pages if not p.is_closed()]
        if not pages:
            break
        try:
            pages[0].wait_for_timeout(poll_ms)
        except Exception:
            break
