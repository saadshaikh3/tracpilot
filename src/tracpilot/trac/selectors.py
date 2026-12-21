"""Every selector and page marker TracPilot uses on Trac, in one place.

A change on the Trac site should mean editing this file only.

Rules:
* Selectors are discovered on the real site with the applicant (Phase 2 capture sessions),
  never guessed. Anything not yet discovered is ``None``; code that needs it raises
  :class:`NotDiscovered` instead of trying a guess.
* Prefer role and label locators over CSS classes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

BASE_URL = "https://apps.trac.jobs"


class NotDiscovered(RuntimeError):
    """A selector hasn't been discovered on the real site yet."""

    def __init__(self, name: str) -> None:
        super().__init__(
            f"The Trac selector '{name}' hasn't been discovered yet. Run a capture session "
            "(`tracpilot dev-capture`) and add it to trac/selectors.py."
        )


def require(value: str | None, name: str) -> str:
    if value is None:
        raise NotDiscovered(name)
    return value


# --------------------------------------------------------------------------- block pages
#
# Discovered 2026-12-21: every Trac URL (including the home page) can return HTTP 403 with
# a Trac-branded Cloudflare Turnstile page titled "Just a moment..." and a "Security check"
# heading. TracPilot must stop when it sees this; only the applicant may complete it.

SECURITY_CHECK_TITLES = ("just a moment",)
# Markers only a challenge page carries: seeing one means the page is a security check.
SECURITY_CHECK_HTML_MARKERS = (
    "_cf_chl_opt",
    "/cdn-cgi/challenge-platform/",
    "cf-chl-widget",
)
# "I'm not a robot" widgets. They count as a security check unless they sit inside one of
# the forms below, where they belong to an ordinary page (discovered 2026-12-21: the Trac
# home page has a reCAPTCHA on its "Create an account" form, not on "Sign in").
CAPTCHA_WIDGET_MARKERS = (
    "g-recaptcha",
    "h-captcha",
    "cf-turnstile",
)
CAPTCHA_ALLOWED_FORM_IDS = ("StartRegistration",)
SECURITY_CHECK_TEXT_MARKERS = (
    "please complete the security check",
    "verify you are human",
    "complete the captcha",
)

# Checked as visible text, lower-cased. Placeholder wording until the real pages are seen.
MFA_TEXT_MARKERS = (
    "verification code",
    "enter the code",
    "one-time passcode",
    "one time passcode",
    "two-factor",
    "authenticator app",
)
UNUSUAL_ACTIVITY_TEXT_MARKERS = (
    "unusual activity",
    "too many requests",
    "temporarily blocked",
    "access denied",
)

# Fields masked in every screenshot TracPilot saves.
MASK_CSS = ("input[type='password']",)
MASK_LABEL_PATTERN = re.compile(r"national\s+insurance|\bNI\s+number\b", re.IGNORECASE)


# --------------------------------------------------------------------------- login


@dataclass(frozen=True)
class LoginSelectors:
    url: str | None = None
    email_label: str | None = None
    password_label: str | None = None
    submit_button_name: str | None = None
    error_text: str | None = None
    logged_in_marker: str | None = None  # e.g. a "Sign out" link name


LOGIN = LoginSelectors()


# --------------------------------------------------------------------------- search


@dataclass(frozen=True)
class SearchSelectors:
    url: str | None = None
    result_item: str | None = None
    result_title_link: str | None = None
    result_reference: str | None = None
    result_employer: str | None = None
    result_location: str | None = None
    result_salary: str | None = None
    result_closing_date: str | None = None
    next_page_link_name: str | None = None


SEARCH = SearchSelectors()


# --------------------------------------------------------------------------- my applications


@dataclass(frozen=True)
class MyApplicationsSelectors:
    url: str | None = None
    row: str | None = None


MY_APPLICATIONS = MyApplicationsSelectors()
