"""Signing in to Trac: session reuse and automatic sign-in with keychain credentials."""

from __future__ import annotations

import json
import re
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from tests.browser import fixture_html, no_pause, offline_page
from tracpilot.db import SessionEvent
from tracpilot.trac import session
from tracpilot.trac.session import CredentialsMissing, LoginFailed, Navigator

LOGIN_PAGE = fixture_html("trac/login_page.html")
DASHBOARD = fixture_html("trac/dashboard.html")
EMAIL, PASSWORD = "applicant@example.org", "correct horse battery"


def test_page_states_from_real_pages() -> None:
    assert session.has_login_form(LOGIN_PAGE)
    assert not session.signed_in(LOGIN_PAGE)
    assert session.login_error_text(LOGIN_PAGE) is None
    assert session.signed_in(DASHBOARD)
    assert not session.has_login_form(DASHBOARD)


def _login_error_page(message: str) -> str:
    """The sign-in page with Trac's error box filled in (the form comes first in the page)."""
    return re.sub(
        r'(class="full_validation alert alert-danger"[^>]*>)',
        lambda m: m.group(1) + message,
        LOGIN_PAGE,
        count=1,
    )


class FakeTrac:
    """Serves the captured Trac pages; signs in when the right credentials are posted."""

    def __init__(self, signed_in: bool = False) -> None:
        self.signed_in = signed_in
        self.posts: list[dict[str, list[str]]] = []

    def __call__(self, request):
        url = request.url
        if not url.startswith("https://apps.trac.jobs/"):
            return None
        if request.method == "POST":
            form = parse_qs(request.post_data or "")
            self.posts.append(form)
            email = form.get("FrmCoreLogin-CandidateSignIn_Email", [""])[0]
            password = form.get("FrmCoreLogin-CandidateSignIn_Password", [""])[0]
            if (email, password) == (EMAIL, PASSWORD):
                self.signed_in = True
                return 200, DASHBOARD
            return 200, _login_error_page("Your email address or password is incorrect.")
        if self.signed_in:
            return 200, DASHBOARD
        return 200, LOGIN_PAGE  # Trac shows the sign-in page when the session has expired


def _nav(page, events: list) -> Navigator:
    return Navigator(page, pause=no_pause, on_event=events.append, cookie_wait_ms=0)


def test_saved_session_is_reused(isolated_home: Path) -> None:
    trac = FakeTrac(signed_in=True)
    events: list[SessionEvent] = []
    asked = []
    with offline_page(trac) as page:
        fresh = session.ensure_logged_in(_nav(page, events), lambda: asked.append(1) or ("", ""))
    assert fresh is False
    assert asked == []  # the keychain isn't even read
    assert events == []
    assert trac.posts == []


def test_expired_session_signs_in_with_keychain_credentials(isolated_home: Path) -> None:
    trac = FakeTrac()
    events: list[SessionEvent] = []
    with offline_page(trac) as page:
        fresh = session.ensure_logged_in(_nav(page, events), lambda: (EMAIL, PASSWORD))
        assert session.signed_in(page.content())
        assert PASSWORD not in page.content()
    assert fresh is True
    assert events == [SessionEvent.LOGIN_EXPIRED, SessionEvent.LOGGED_IN]
    assert len(trac.posts) == 1  # one attempt


def test_wrong_password_stops_without_retrying(isolated_home: Path) -> None:
    trac = FakeTrac()
    events: list[SessionEvent] = []
    with offline_page(trac) as page, pytest.raises(LoginFailed) as exc:
        session.ensure_logged_in(_nav(page, events), lambda: (EMAIL, "wrong password"))
    assert len(trac.posts) == 1
    assert events[-1] is SessionEvent.LOGIN_FAILED
    assert "incorrect" in str(exc.value)
    assert "wrong password" not in str(exc.value)
    assert EMAIL not in str(exc.value)


def test_missing_credentials(isolated_home: Path) -> None:
    with offline_page(FakeTrac()) as page, pytest.raises(CredentialsMissing):
        session.ensure_logged_in(_nav(page, []), lambda: (EMAIL, None))


def test_unrecognised_page_is_reported_as_site_change(isolated_home: Path) -> None:
    def handler(request):
        if request.url.startswith("https://apps.trac.jobs/"):
            return 200, "<html><title>Trac</title><body><p>Something new</p></body></html>"
        return None

    with offline_page(handler) as page, pytest.raises(session.SiteChanged) as exc:
        session.ensure_logged_in(_nav(page, []), lambda: (EMAIL, PASSWORD))
    assert "site-changes" in str(exc.value)


# --------------------------------------------------------------------------- one time passcode

# The form's ids and wording are Trac's (seen 2026-12-22).
OTP_FORM = (
    '<form id="FrmOTP"><p>We have sent a one time passcode to you at your registered address.'
    '</p><label for="FrmOTP.otp">One time passcode</label>'
    '<input id="FrmOTP.otp" autocomplete="one-time-code" type="text"></form>'
)
SIGNED_IN = '<main><a href="/sign-out">Sign out</a></main>'


def _ajax_trac(*steps: tuple[int, str]):
    """Like the real site: submitting changes the page in place, after a delay.

    Each step is (milliseconds after submitting, new content of the sign-in box).
    """
    script = f"""<script>
    document.getElementById("FrmCoreLogin-CandidateSignIn").addEventListener("submit", (e) => {{
      e.preventDefault();
      const box = e.target.parentElement;
      for (const [ms, html] of {json.dumps(steps)}) setTimeout(() => box.innerHTML = html, ms);
    }});</script>"""
    # Opened while signed out, the real page already shows this message before anything is
    # submitted (seen 2026-12-22). It isn't an answer to the email and password.
    start = _login_error_page("You must be signed in to view the page. Please sign in below")
    page = start.replace("</body>", script.replace("</main>", "<\\/main>") + "</body>")
    assert script[:8] in page

    def handler(request):
        return (200, page) if request.url.startswith("https://apps.trac.jobs/") else None

    return handler


def test_waits_for_applicant_to_enter_passcode(isolated_home: Path) -> None:
    events: list[SessionEvent] = []
    notes: list[str] = []
    with offline_page(_ajax_trac((800, OTP_FORM), (2500, SIGNED_IN))) as page:
        nav = Navigator(
            page,
            pause=no_pause,
            on_event=events.append,
            notify=notes.append,
            wait_seconds=60,
            cookie_wait_ms=0,
        )
        assert session.ensure_logged_in(nav, lambda: (EMAIL, PASSWORD)) is True
    assert "one time passcode" in notes[0]
    assert events == [
        SessionEvent.LOGIN_EXPIRED,
        SessionEvent.SECURITY_CHECK_SHOWN,
        SessionEvent.SECURITY_CHECK_CLEARED,
        SessionEvent.LOGGED_IN,
    ]


def test_passcode_not_entered_ends_as_blocked(isolated_home: Path) -> None:
    for wait in (0, 1.5):  # hidden run: no wait; visible run: the applicant is away
        with (
            offline_page(_ajax_trac((300, OTP_FORM))) as page,
            pytest.raises(session.BlockDetected) as exc,
        ):
            nav = Navigator(page, pause=no_pause, wait_seconds=wait, cookie_wait_ms=0)
            session.ensure_logged_in(nav, lambda: (EMAIL, PASSWORD))
        assert exc.value.kind is session.BlockKind.MFA


def test_expired_passcode_is_not_called_a_wrong_password(isolated_home: Path) -> None:
    form = '<form id="FrmCoreLogin-CandidateSignIn"></form>'
    with (
        offline_page(_ajax_trac((300, OTP_FORM), (2000, form))) as page,
        pytest.raises(LoginFailed, match="passcode"),
    ):
        nav = Navigator(page, pause=no_pause, wait_seconds=60, cookie_wait_ms=0)
        session.ensure_logged_in(nav, lambda: (EMAIL, PASSWORD))


def test_no_answer_is_not_called_a_wrong_password(isolated_home: Path, monkeypatch) -> None:
    monkeypatch.setattr(session, "LOGIN_ANSWER_SECONDS", 1.0)
    with offline_page(_ajax_trac()) as page, pytest.raises(session.SiteChanged, match="answer"):
        nav = Navigator(page, pause=no_pause, wait_seconds=60, cookie_wait_ms=0)
        session.ensure_logged_in(nav, lambda: (EMAIL, PASSWORD))


def test_brief_error_while_submitting_is_ignored(isolated_home: Path) -> None:
    loading = (
        '<form id="FrmCoreLogin-CandidateSignIn">'
        '<div class="full_validation alert-danger">Loading, please wait</div></form>'
    )
    steps = ((100, loading), (900, OTP_FORM), (2500, SIGNED_IN))
    with offline_page(_ajax_trac(*steps)) as page:
        nav = Navigator(page, pause=no_pause, wait_seconds=60, cookie_wait_ms=0)
        assert session.ensure_logged_in(nav, lambda: (EMAIL, PASSWORD)) is True
