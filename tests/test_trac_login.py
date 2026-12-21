"""Signing in to Trac: session reuse and automatic sign-in with keychain credentials."""

from __future__ import annotations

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
