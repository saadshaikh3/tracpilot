"""Signing in to Trac: session reuse and automatic sign-in with keychain credentials."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs

import pytest

from tests.browser import fixture_html, no_pause, offline_page
from tracpilot import secrets
from tracpilot.db import SessionEvent
from tracpilot.trac import saved_login, session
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


# --------------------------------------------------------------------------- keeping the login


class CookieTrac:
    """Trac with a login cookie: pages show the dashboard only while the cookie is valid."""

    def __init__(self) -> None:
        self.valid = "abc"
        self.posts = 0

    def __call__(self, request):
        if not request.url.startswith("https://apps.trac.jobs/"):
            return None
        if request.method == "POST":
            self.posts += 1
            cookie = f"<script>document.cookie = 'prs={self.valid}; path=/'</script>"
            return 200, DASHBOARD.replace("</body>", cookie + "</body>")
        show = (
            f"<script>if (document.cookie.includes('prs={self.valid}'))"
            """ document.body.innerHTML = '<a href="/sign-out">Sign out</a>';</script>"""
        )
        return 200, LOGIN_PAGE.replace("</body>", show + "</body>")


def _credentials() -> tuple[str, str]:
    return EMAIL, PASSWORD


def test_login_is_kept_for_the_next_browser(isolated_home: Path, memory_keyring) -> None:
    trac = CookieTrac()
    with offline_page(trac) as page:
        assert session.ensure_logged_in(_nav(page, []), _credentials) is True
    first = saved_login.info()
    assert first is not None

    with offline_page(trac) as page:  # a new browser: its session cookies are gone
        assert page.context.cookies() == []
        assert session.ensure_logged_in(_nav(page, []), _credentials) is False
    assert trac.posts == 1  # no second sign-in, so no second passcode
    again = saved_login.info()
    assert again.signed_in_at == first.signed_in_at
    assert again.last_worked_at > first.last_worked_at

    # Trac ends the login: it is forgotten, and TracPilot signs in again.
    trac.valid = "new"
    notes: list[str] = []
    with offline_page(trac) as page:
        nav = Navigator(page, pause=no_pause, notify=notes.append, cookie_wait_ms=0)
        assert session.ensure_logged_in(nav, _credentials) is True
    assert trac.posts == 2
    assert "no longer accepts the saved login" in notes[0]
    assert "abc" not in memory_keyring.store[("tracpilot", "trac_session")]
    # Nothing but the keychain holds the cookie.
    files = [p for p in isolated_home.rglob("*") if p.is_file()]
    assert not any(b"prs" in p.read_bytes() for p in files)


def test_refused_login_is_forgotten_even_if_signing_in_fails(isolated_home: Path) -> None:
    trac = CookieTrac()
    with offline_page(trac) as page:
        session.ensure_logged_in(_nav(page, []), _credentials)
    trac.valid = "new"
    with offline_page(trac) as page, pytest.raises(CredentialsMissing):
        session.ensure_logged_in(_nav(page, []), lambda: (None, None))
    assert saved_login.info() is None


def test_damaged_saved_login_is_ignored() -> None:
    secrets.set_secret(secrets.SecretKey.TRAC_SESSION, "not json")
    assert saved_login.info() is None
    assert saved_login.restore(None) is False


def test_ago() -> None:
    now = datetime(2026, 12, 22, 12, tzinfo=UTC)
    ages = [timedelta(seconds=5), timedelta(minutes=1), timedelta(hours=5), timedelta(days=3)]
    said = [saved_login.ago(now - age, now) for age in ages]
    assert said == ["just now", "1 minute ago", "5 hours ago", "3 days ago"]


# --------------------------------------------------------------------------- password again

APPLICATION = "https://apps.trac.jobs/application/1?CandidateTask=DraftApplicationTask"
WANTED = f"<title>Application | Trac</title><h1>Application</h1>{SIGNED_IN}"


class IdleTrac:
    """Still signed in, but asks for the password first. Ids and wording seen 2026-12-27."""

    def __init__(self) -> None:
        self.idle, self.posts = True, []

    def box(self, error: str = "") -> str:
        form = (
            '<form id="Authentication" action="/authenticate" method="post">'
            f'<div class="invalid-feedback {"" if error else "hide"}">{error}</div>'
            '<input type="password" name="pass"><input type="submit" id="Authentication.submit"'
            ' value="Submit"></form>'
        )
        return (
            f"<title>Authenticate | Trac</title>{SIGNED_IN}<div id=box></div><script>"
            f"setTimeout(() => {{ document.getElementById('box').innerHTML = {json.dumps(form)};"
            " }, 300);</script>"
        )

    def __call__(self, request):
        if not request.url.startswith("https://apps.trac.jobs/"):
            return None
        if request.method == "POST":
            self.posts.append(parse_qs(request.post_data or ""))
            if self.posts[-1] != {"pass": [PASSWORD]}:
                return 200, self.box("Your password is incorrect.")
            self.idle = False
            return 200, f"<title>Dashboard | Trac</title>{SIGNED_IN}"
        return 200, self.box() if self.idle else WANTED


def _idle_nav(page, password: str | None, events: list) -> Navigator:
    return Navigator(
        page, pause=no_pause, on_event=events.append, cookie_wait_ms=0,
        credentials=lambda: (EMAIL, password),
    )  # fmt: skip


def test_password_is_given_again_after_inactivity(isolated_home: Path) -> None:
    trac = IdleTrac()
    with offline_page(trac) as page:
        _idle_nav(page, PASSWORD, []).goto(APPLICATION)
        assert page.url == APPLICATION and "<h1>Application</h1>" in page.content()
    assert len(trac.posts) == 1


def test_a_refused_password_is_not_tried_again(isolated_home: Path) -> None:
    trac, events = IdleTrac(), []
    with offline_page(trac) as page, pytest.raises(LoginFailed) as exc:
        _idle_nav(page, "wrong password", events).goto(APPLICATION)
    assert len(trac.posts) == 1 and events == [SessionEvent.LOGIN_FAILED]
    assert "incorrect" in str(exc.value) and "wrong password" not in str(exc.value)


def test_password_box_without_a_saved_password(isolated_home: Path) -> None:
    trac = IdleTrac()
    with offline_page(trac) as page, pytest.raises(CredentialsMissing):
        _idle_nav(page, None, []).goto(APPLICATION)
    assert trac.posts == []


def test_the_password_is_only_for_trac(isolated_home: Path) -> None:
    def elsewhere(request):
        return 200, IdleTrac().box()

    with offline_page(elsewhere) as page:
        _idle_nav(page, PASSWORD, []).goto("https://apps.trac.jobs.example.org/x")
        page.wait_for_timeout(500)
        assert page.locator("input[type=password]").input_value() == ""
