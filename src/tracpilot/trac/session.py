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

from tracpilot import lock, paths
from tracpilot.db import SessionEvent
from tracpilot.trac import saved_login
from tracpilot.trac import selectors as sel

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from playwright.sync_api import BrowserContext, Locator, Page

    from tracpilot.config import Settings
    from tracpilot.trac.find_way import Guide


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
    with lock.hold(), sync_playwright() as p:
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


# --------------------------------------------------------------------------- site changes


class SiteChanged(RuntimeError):
    """An expected element wasn't on the page: Trac's layout has probably changed (§9)."""


def site_changed(page: Page, step: str, detail: str) -> SiteChanged:
    """Save the page for the developer and return an exception to raise."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = paths.site_changes_dir() / f"{stamp}-{step}"
    with suppress(Exception):
        save_evidence(page, folder, step)
    return SiteChanged(
        f"{detail} The site may have changed; the page was saved in {folder}. "
        "Selectors live in trac/selectors.py."
    )


# --------------------------------------------------------------------------- navigation


def dismiss_cookie_banner(page: Page, timeout_ms: int = 1500) -> bool:
    """Decline optional cookies if the banner is showing (it blocks the page until answered)."""
    button = page.locator(sel.COOKIE_REJECT_BUTTON)
    try:
        if timeout_ms > 0:  # (a Playwright timeout of 0 would mean "wait forever")
            button.wait_for(state="visible", timeout=timeout_ms)
        elif not button.is_visible():
            return False
    except Exception:
        return False
    with suppress(Exception):
        button.click(timeout=5000)
        return True
    return False


class Navigator:
    """Moves around the site politely: pause, load, check for blocks, clear the cookie banner.

    Every page TracPilot opens goes through :meth:`goto` or :meth:`settle`, so pacing (§1.4)
    and block handling (§1.5) can't be skipped by accident.
    """

    def __init__(
        self,
        page: Page,
        *,
        min_delay: float = 2.0,
        max_delay: float = 6.0,
        wait_seconds: float = 0,
        notify: Callable[[str], None] | None = None,
        on_event: Callable[[SessionEvent], None] | None = None,
        pause: Callable[[float, float], None] = polite_pause,
        cookie_wait_ms: int = 1500,
        credentials: Callable[[], tuple[str | None, str | None]] | None = None,
        guide: Guide | None = None,
    ) -> None:
        self.page = page
        self.guide = guide  # chooses clicks on pages TracPilot doesn't know
        self.credentials = credentials  # the keychain's, unless a test gives others
        self.cookie_wait_ms = cookie_wait_ms
        self.min_delay = min_delay
        self.max_delay = max_delay
        self.wait_seconds = wait_seconds
        self.notify = notify
        self.on_event = on_event
        self._pause = pause

    @classmethod
    def for_run(
        cls,
        page: Page,
        settings: Settings,
        *,
        headed: bool,
        notify: Callable[[str], None] | None = None,
        on_event: Callable[[SessionEvent], None] | None = None,
    ) -> Navigator:
        return cls(
            page,
            min_delay=settings.limits.min_delay_seconds,
            max_delay=settings.limits.max_delay_seconds,
            wait_seconds=wait_seconds_for(settings, headed),
            notify=notify,
            on_event=on_event,
        )

    def find_way(self, goal: str, reached: Callable[[], bool]) -> bool:
        """On a page TracPilot doesn't know, let Claude choose clicks towards ``goal``."""
        return self.guide is not None and self.guide.find(self, goal, reached)

    def pause(self) -> None:
        self._pause(self.min_delay, self.max_delay)

    def goto(self, url: str) -> None:
        self.pause()
        response = self.page.goto(url, wait_until="load")
        self.settle(response.status if response else None, paused=True)
        if asks_for_password(self.page):
            confirm_password(self, self.credentials or _keychain_credentials)
            self.pause()
            response = self.page.goto(url, wait_until="load")  # the page that was wanted
            self.settle(response.status if response else None, paused=True)
            if asks_for_password(self.page):
                raise site_changed(self.page, "password", "Trac keeps asking for the password.")

    def settle(self, status: int | None = None, *, paused: bool = False) -> None:
        """Call after anything that loads a page (a click on a link or a submit button)."""
        if not paused:
            with suppress(Exception):
                self.page.wait_for_load_state("load", timeout=30000)
        check_page(
            self.page,
            status,
            wait_seconds=self.wait_seconds,
            notify=self.notify,
            on_event=self.on_event,
        )
        dismiss_cookie_banner(self.page, self.cookie_wait_ms)


# --------------------------------------------------------------------------- login


class LoginFailed(RuntimeError):
    """Trac rejected the stored email or password. Never retried (§9)."""


class CredentialsMissing(RuntimeError):
    """No Trac email or password in the keychain."""


def _soup(html: str):
    from bs4 import BeautifulSoup

    return BeautifulSoup(html, "html.parser")


def signed_in(html: str) -> bool:
    """True if the page shows the signed-in account menu."""
    return _soup(html).select_one(sel.LOGIN.signed_in_marker) is not None


def has_login_form(html: str) -> bool:
    return _soup(html).select_one(sel.LOGIN.form) is not None


def login_error_text(html: str, form_css: str = sel.LOGIN.form) -> str | None:
    """The error Trac shows on the sign-in form after a failed attempt, if any."""
    form = _soup(html).select_one(form_css)
    if form is None:
        return None
    parts = [
        _SPACE.sub(" ", el.get_text(" ")).strip()
        for el in form.select(f"{sel.LOGIN.error_box}, {sel.LOGIN.field_error}")
        if "display: none" not in (el.get("style") or "").replace(":none", ": none")
    ]
    text = " ".join(p for p in parts if p)
    return text or None


class LoginState(StrEnum):
    SIGNED_IN = "signed_in"
    CODE_NEEDED = "code_needed"
    REJECTED = "rejected"  # the sign-in form is showing an error
    BLOCKED = "blocked"
    FORM = "form"  # the sign-in form, no error (yet)
    OTHER = "other"  # between pages, or a page TracPilot doesn't know


LOGIN_ANSWER_SECONDS = 30.0


def login_state(page: Page, shown_before: str | None = None) -> LoginState:
    """What the page shows now. ``shown_before`` is a message the sign-in form already had
    before anything was submitted, which therefore isn't an answer."""
    try:
        html = page.content()
        if signed_in(html):
            return LoginState.SIGNED_IN
        if _soup(html).select_one(sel.LOGIN.otp_form) is not None:
            return LoginState.CODE_NEEDED
        if login_error_text(html) not in (None, shown_before):
            return LoginState.REJECTED
        if classify(page) is not None:
            return LoginState.BLOCKED
        return LoginState.FORM if has_login_form(html) else LoginState.OTHER
    except Exception:  # the page is navigating (or was closed)
        return LoginState.OTHER


def wait_for_login_result(
    page: Page, shown_before: str | None = None, settle_seconds: float = 2.0
) -> LoginState:
    """Wait for Trac to answer the sign-in form.

    Trac answers in the background and then changes the page, so the page's load state says
    nothing about whether the answer has arrived. An error or block has to stay up for
    ``settle_seconds``, so something shown briefly on the way isn't taken for the answer.
    """
    deadline = time.monotonic() + LOGIN_ANSWER_SECONDS
    previous, since = None, 0.0
    while True:
        state = login_state(page, shown_before)
        now = time.monotonic()
        if state is not previous:
            previous, since = state, now
        if state in (LoginState.SIGNED_IN, LoginState.CODE_NEEDED):
            return state
        if state in (LoginState.REJECTED, LoginState.BLOCKED) and now - since >= settle_seconds:
            return state
        if now >= deadline or page.is_closed():
            return state
        page.wait_for_timeout(250)


def wait_for_code(nav: Navigator, poll_seconds: float = 1.0) -> None:
    """Hold the window open while the applicant enters Trac's one time passcode.

    TracPilot only watches: it never reads, asks for or types the code. A mistyped code
    leaves the form up, so the applicant can simply try again. Raises if they don't finish.
    """
    page = nav.page
    emit = nav.on_event or (lambda _e: None)
    emit(SessionEvent.SECURITY_CHECK_SHOWN)
    state = LoginState.CODE_NEEDED
    if nav.wait_seconds > 0:
        minutes = max(1, round(nav.wait_seconds / 60))
        if nav.notify:
            nav.notify(
                "Trac has emailed you a one time passcode. Type it in the TracPilot browser "
                f"window and press Sign in. Waiting up to {minutes} minutes."
            )
        deadline = time.monotonic() + nav.wait_seconds
        form_seen = 0
        while time.monotonic() < deadline and not page.is_closed():
            page.wait_for_timeout(int(poll_seconds * 1000))
            state = login_state(page)
            if state is LoginState.SIGNED_IN:
                emit(SessionEvent.SECURITY_CHECK_CLEARED)
                return
            # Back at the email and password form for a few polls: the code ran out.
            form_seen = form_seen + 1 if state in (LoginState.FORM, LoginState.REJECTED) else 0
            if form_seen >= 3:
                emit(SessionEvent.LOGIN_FAILED)
                raise LoginFailed(
                    "Trac went back to its sign-in page, so the passcode was probably too old "
                    "or entered wrongly too many times. Run the command again for a new one."
                )
        if page.is_closed():
            emit(SessionEvent.LOGIN_FAILED)
            raise LoginFailed(
                "The browser window was closed before the passcode was entered. "
                "Run the command again for a new one."
            )
    emit(SessionEvent.SECURITY_CHECK_TIMEOUT)
    if state is LoginState.OTHER:
        raise site_changed(page, "login", "Trac showed an unknown page after the passcode.")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    folder = save_evidence(page, paths.log_dir() / "blocks" / stamp, BlockKind.MFA.value)
    raise BlockDetected(BlockKind.MFA, page.url, folder)


def asks_for_password(page: Page) -> bool:
    """Trac wants the password again after the account was idle, though it is still signed in."""
    if not page.url.startswith(sel.BASE_URL + "/"):
        return False  # the password is only ever for Trac itself
    if page.title().startswith(sel.LOGIN.confirm_title):
        with suppress(Exception):  # a script puts the box on the page
            page.locator(sel.LOGIN.confirm_password).wait_for(state="visible", timeout=10000)
    return page.locator(sel.LOGIN.confirm_password).count() > 0


def confirm_password(
    nav: Navigator, credentials: Callable[[], tuple[str | None, str | None]]
) -> None:
    """Enter the keychain password in Trac's "Password required" box, once."""
    page = nav.page
    emit = nav.on_event or (lambda _e: None)
    _, password = credentials()
    if not password:
        raise CredentialsMissing(
            "Trac asked for your password again, but it isn't saved."
            " Run `tracpilot setup --only trac`."
        )
    page.locator(sel.LOGIN.confirm_password).fill(password)
    nav.pause()
    page.locator(sel.LOGIN.confirm_button).click()
    deadline = time.monotonic() + LOGIN_ANSWER_SECONDS
    while time.monotonic() < deadline and not page.is_closed():
        page.wait_for_timeout(500)
        try:
            html = page.content()
            soup = _soup(html)
        except Exception:  # moving to the next page
            continue
        if soup.select_one(sel.LOGIN.otp_form) is not None:
            wait_for_code(nav)
            return
        if error := login_error_text(html, sel.LOGIN.confirm_form):
            emit(SessionEvent.LOGIN_FAILED)
            raise LoginFailed(
                "Trac asked for your password again and didn't accept the saved one, so TracPilot"
                f" stopped without trying again. Trac said: {error} Check it with"
                " `tracpilot setup --only trac`."
            )
        if soup.select_one(sel.LOGIN.confirm_form) is None and signed_in(html):
            nav.settle()
            return
    raise site_changed(page, "password", "Trac didn't answer after the password was entered.")


def ensure_logged_in(
    nav: Navigator,
    credentials: Callable[[], tuple[str | None, str | None]] | None = None,
) -> bool:
    """Make sure the browser is signed in to Trac. Returns True if it had to sign in.

    The login kept from the last run is reused when Trac still accepts it, and forgotten
    when it doesn't. Otherwise the email and
    password are read from the keychain at this moment and typed into Trac's sign-in form;
    they are never written anywhere else. If Trac then asks for its one time passcode, a
    visible run waits for the applicant to type it. Wrong credentials stop the run (no retry).
    """
    page = nav.page
    emit = nav.on_event or (lambda _e: None)
    kept = saved_login.info() if saved_login.restore(page.context) else None
    nav.goto(sel.LOGIN.dashboard_url)
    if signed_in(page.content()):
        saved_login.save(page.context, new_login=False)
        return False
    if not has_login_form(page.content()):
        nav.goto(sel.LOGIN.url)
        if signed_in(page.content()):
            return False
        if not has_login_form(page.content()) and not nav.find_way(
            "Trac's sign-in form (email address and password) is on the page.",
            lambda: has_login_form(page.content()) or signed_in(page.content()),
        ):
            raise site_changed(page, "login", "Couldn't find Trac's sign-in form.")
        if signed_in(page.content()):
            return False
    emit(SessionEvent.LOGIN_EXPIRED)
    saved_login.forget()
    if kept and nav.notify:
        nav.notify(
            "Trac no longer accepts the saved login (signed in "
            f"{saved_login.ago(kept.signed_in_at)}, last worked "
            f"{saved_login.ago(kept.last_worked_at)}), so TracPilot signs in again."
        )

    email, password = (credentials or _keychain_credentials)()
    if not email or not password:
        raise CredentialsMissing(
            "Your Trac email or password isn't saved. Run `tracpilot setup --only trac`."
        )
    form = page.locator(sel.LOGIN.form)
    form.get_by_label(sel.LOGIN.email_label, exact=True).fill(email)
    form.get_by_label(sel.LOGIN.password_label, exact=True).fill(password)
    # Opened while signed out, the page already says "You must be signed in to view the page".
    shown_before = login_error_text(page.content())
    nav.pause()
    form.get_by_role("button", name=sel.LOGIN.submit_button_name).click()
    state = wait_for_login_result(page, shown_before)
    if state is LoginState.BLOCKED:
        nav.settle()  # waits for the applicant, or raises
        state = wait_for_login_result(page, shown_before)
    if state is LoginState.CODE_NEEDED:
        wait_for_code(nav)
        state = LoginState.SIGNED_IN
    if state is LoginState.SIGNED_IN:
        nav.settle()
        emit(SessionEvent.LOGGED_IN)
        if not saved_login.save(page.context, new_login=True) and nav.notify:
            nav.notify("The login couldn't be saved, so the next run has to sign in again.")
        return True
    if state is LoginState.REJECTED:
        emit(SessionEvent.LOGIN_FAILED)
        error = login_error_text(page.content())
        message = f" Trac said: {error}" if error else ""
        raise LoginFailed(
            "Trac didn't accept the saved email and password, so TracPilot stopped without "
            f"trying again.{message} Check them with `tracpilot setup --only trac`."
        )
    if state is LoginState.FORM:
        raise site_changed(page, "login", "Trac didn't answer the sign-in form.")
    raise site_changed(page, "login", "Signing in to Trac didn't reach a recognised page.")


def wait_for_manual_login(nav: Navigator, poll_seconds: float = 1.0) -> bool:
    """Wait while the applicant signs in by hand, then keep the login."""
    deadline = time.monotonic() + nav.wait_seconds
    while not nav.page.is_closed() and time.monotonic() < deadline:
        if login_state(nav.page) is LoginState.SIGNED_IN:
            saved_login.save(nav.page.context, new_login=True)
            return True
        with suppress(Exception):
            nav.page.wait_for_timeout(int(poll_seconds * 1000))
    return False


def _keychain_credentials() -> tuple[str | None, str | None]:
    from tracpilot import secrets

    return (
        secrets.get_secret(secrets.SecretKey.TRAC_EMAIL),
        secrets.get_secret(secrets.SecretKey.TRAC_PASSWORD),
    )
