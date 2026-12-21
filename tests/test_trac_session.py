from __future__ import annotations

from pathlib import Path

import pytest

from tracpilot.trac import capture, session
from tracpilot.trac import selectors as sel
from tracpilot.trac.session import BlockDetected, BlockKind, detect_block

FIXTURES = Path(__file__).parent / "fixtures" / "trac"


def test_real_trac_security_check_page_is_a_block() -> None:
    html = (FIXTURES / "security_check.html").read_text(encoding="utf-8")
    assert detect_block(html, title="Just a moment...", status=403) is BlockKind.SECURITY_CHECK
    # Still detected from the markup alone, without the title or status.
    assert detect_block(html) is BlockKind.SECURITY_CHECK


@pytest.mark.parametrize(
    "html",
    [
        '<div class="g-recaptcha" data-sitekey="x"></div>',
        '<div class="h-captcha" data-sitekey="x"></div>',
        '<div class="cf-turnstile" data-sitekey="x"></div>',
        "<p>Please verify you are human</p>",
    ],
)
def test_other_captchas(html: str) -> None:
    assert detect_block(f"<html><body>{html}</body></html>") is BlockKind.SECURITY_CHECK


def test_mfa_and_unusual_activity() -> None:
    mfa = "<h1>Enter the code</h1><p>We sent a verification code to your email.</p>"
    assert detect_block(mfa) is BlockKind.MFA
    assert detect_block("<p>We noticed unusual activity</p>") is BlockKind.UNUSUAL_ACTIVITY
    assert detect_block("<p>Slow down</p>", status=429) is BlockKind.UNUSUAL_ACTIVITY


def test_normal_page_is_not_a_block() -> None:
    html = (
        "<html><head><title>Staff Nurse - Trac</title><script>var x=1;</script></head>"
        "<body><h1>Staff Nurse</h1><p>Band 5, Leeds</p></body></html>"
    )
    assert detect_block(html, title="Staff Nurse - Trac", status=200) is None


def test_visible_text_ignores_scripts_and_styles() -> None:
    html = "<style>.a{}</style><script>verification code</script><p>Hello &amp; welcome</p>"
    assert session.visible_text(html) == "Hello & welcome"
    assert detect_block(html) is None


def test_block_message_tells_applicant_what_to_do(tmp_path: Path) -> None:
    exc = BlockDetected(BlockKind.SECURITY_CHECK, "https://apps.trac.jobs/", tmp_path)
    text = str(exc)
    assert "tracpilot login --headed" in text
    assert "did not try to get past it" in text
    assert str(tmp_path) in text


def test_password_values_are_stripped() -> None:
    html = (
        '<input type="email" value="me@example.org">'
        '<input name="pw" type="password" value="hunter2" autocomplete="off">'
        "<input type='password' value='s3cret'>"
    )
    out = session.strip_password_values(html)
    assert "hunter2" not in out
    assert "s3cret" not in out
    assert "me@example.org" in out


def test_undiscovered_selectors_refuse_to_guess() -> None:
    with pytest.raises(sel.NotDiscovered):
        sel.require(sel.LOGIN.email_label, "LOGIN.email_label")
    assert sel.require("Email address", "x") == "Email address"


@pytest.mark.parametrize(
    ("url", "slug"),
    [
        ("https://apps.trac.jobs/", "home"),
        ("https://apps.trac.jobs/job/12345?x=1", "job-12345"),
        ("https://apps.trac.jobs/Account/Login#top", "account-login"),
    ],
)
def test_capture_slugs(url: str, slug: str) -> None:
    assert capture.slug_for(url) == slug


SIGN_IN_PAGE = """<html><head><title>Welcome | Trac</title>
<script src="https://www.google.com/recaptcha/api.js"></script></head><body>
<form name="FrmCoreLogin-CandidateSignIn" id="FrmCoreLogin-CandidateSignIn" method="post">
<input type="email" name="email"><input type="password" name="password"></form>
<form name="StartRegistration" id="StartRegistration" method="post">
<input type="email" name="emailaddress">
<div class="g-recaptcha" id="StartRegistration.captcha" data-sitekey="x"></div></form>
<div style="visibility: hidden"><div class="g-recaptcha-bubble-arrow"></div></div>
</body></html>"""


def test_create_account_recaptcha_is_not_a_block() -> None:
    # The real Trac home page carries a reCAPTCHA on "Create an account" only.
    assert detect_block(SIGN_IN_PAGE, "Welcome | Trac") is None


def test_recaptcha_on_sign_in_form_is_a_block() -> None:
    html = SIGN_IN_PAGE.replace(
        '<input type="password" name="password">',
        '<input type="password" name="password"><div class="g-recaptcha"></div>',
    )
    assert detect_block(html, "Welcome | Trac") is BlockKind.SECURITY_CHECK
