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
MASK_CSS = ("input[type='password']", "input[autocomplete='one-time-code']")
MASK_LABEL_PATTERN = re.compile(r"national\s+insurance|\bNI\s+number\b", re.IGNORECASE)


# --------------------------------------------------------------------------- cookie banner
#
# Both sites use the same OneTrust banner, which dims the page and blocks input until it is
# answered. TracPilot always declines optional cookies.

COOKIE_REJECT_BUTTON = "#onetrust-reject-all-handler"


# --------------------------------------------------------------------------- login
#
# Discovered 2026-12-21 on https://apps.trac.jobs/ ("Welcome | Trac"). The sign-in form sits
# beside a "Create an account" form that has its own "Email address" box, so every login
# locator is scoped to the sign-in form.
#
# Trac's sign-in cookie lasts only while the browser is open (checked 2026-12-21), so each
# run signs in again with the keychain credentials; the saved profile still keeps the cookie
# choice and any security check the applicant completed.


@dataclass(frozen=True)
class LoginSelectors:
    url: str = BASE_URL + "/"
    form: str = "#FrmCoreLogin-CandidateSignIn"
    email_label: str = "Email address"
    password_label: str = "Password"
    submit_button_name: str = "Sign in"
    error_box: str = ".full_validation.alert-danger"  # within the form
    field_error: str = ".invalid-feedback:not(.hide)"  # within the form
    # One time passcode, emailed by Trac after the password (discovered 2026-12-22). Trac
    # swaps this form in for the sign-in form without loading a new page.
    otp_form: str = "#FrmOTP"
    # "Password required: a period of inactivity on your account ..." (seen 2026-12-27). Trac
    # shows it at the address that was asked for, still signed in, titled "Authenticate | Trac".
    confirm_title: str = "Authenticate"
    confirm_form: str = "#Authentication"
    confirm_password: str = "#Authentication input[type='password']"
    confirm_button: str = "#Authentication\\.submit"
    # Present on every page once signed in (account menu > Sign out).
    signed_in_marker: str = "a[href^='/sign-out']"
    dashboard_url: str = BASE_URL + "/dashboard"


LOGIN = LoginSelectors()


# --------------------------------------------------------------------------- search
#
# Discovered 2026-12-21. Trac's own "Job Search" link goes to HealthJobsUK, Trac's public job
# board (same operator). Searching happens there; adverts link back to Trac to apply:
#   healthjobsuk.com/job/.../<Specialty>-v8419222  ->  apps.trac.jobs/job-advert/8419222
# The number is Trac's vacancy id and is used as the job's reference in TracPilot.
#
# Each sector has its own search page with its own occupation and grade lists, so a filter
# set names its sector, and the drop-down choices are matched by their visible labels.

SEARCH_BASE_URL = "https://www.healthjobsuk.com"
SEARCH_HOME_URL = SEARCH_BASE_URL + "/"
VACANCY_ID_IN_URL = re.compile(r"-v(\d+)(?:[/?#]|$)")
ADVERT_URL_TEMPLATE = BASE_URL + "/job-advert/{vacancy_id}"


@dataclass(frozen=True)
class SearchSelectors:
    # Sector links on the HealthJobsUK home page: <a href="/job_search/s2/Medical_Dental">
    sector_link: str = "a[href^='/job_search/s']"
    form: str = "#JobSearch"
    keywords: str = "#JobSearch\\.q"
    occupation: str = "#JobSearch\\.d"
    grade: str = "#JobSearch\\.g"
    region: str = "#JobSearch\\.re\\.0"
    location: str = "#JobSearch\\.re\\.1"
    organisation: str = "#JobSearch\\.re\\.2"
    region_uk_label: str = "UK"
    submit: str = "#JobSearch\\.Submit"
    # Results page (also parsed offline with the same CSS selectors).
    result_item: str = "li.hj-job"
    result_link: str = "a[data-testid='job-title']"
    result_title: str = ".hj-jobtitle"
    result_grade: str = ".hj-grade"
    result_employer: str = ".hj-employername"
    result_location: str = ".hj-locationtown"
    result_speciality: str = ".hj-primaryspeciality"
    result_salary: str = ".hj-salary"
    field_caption: str = ".hj-field-caption"  # "Speciality:", "Salary:" inside a field
    next_page: str = "nav[aria-label='Pagination'] a[aria-label='Next page']"


SEARCH = SearchSelectors()


# --------------------------------------------------------------------------- my applications
#
# Discovered 2026-12-21 on https://apps.trac.jobs/applicationlist (10 per page). The
# dashboard shows the 5 most recent in the same card layout.


@dataclass(frozen=True)
class MyApplicationsSelectors:
    url: str = BASE_URL + "/applicationlist"
    card: str = "article.app-vac-list-item"
    status: str = ".desktop-status .status"
    reference: str = ".reference"  # "Job ref <span.ref-id>" and "Application ID <span.ref-id>"
    reference_value: str = ".ref-id"
    title: str = ".job-title"
    employer: str = ".job-employer"
    info_term: str = "dl.vac-info-row dt"
    status_date: str = ".desktop-status .status-date"
    manage_link: str = ".card-footer a[href^='/application/']"
    next_page: str = "nav[aria-label='Pagination'] a[aria-label='Next page']"


MY_APPLICATIONS = MyApplicationsSelectors()


# --------------------------------------------------------------------------- starting one
#
# Discovered 2026-12-21 (capture of a real job advert and the draft it created).
# The advert page holds a short "Start your application" form; continuing creates a draft
# application whose page asks how to start it.


@dataclass(frozen=True)
class StartApplicationSelectors:
    form: str = "#PreAppQuestions"
    heading: str = "Start your application"
    # Questions differ by trust; each is a select or a radio group labelled by its question.
    immigration_radio_name: str = "PreAppQuestions_Immigrationimmigration"
    immigration_details: str = "#PreAppQuestions\\.Immigrationimmigrationdetails"
    prescreen_select: str = "select[id^='PreAppQuestions.PreScreeningquestion-']"
    current_employee_select: str = "select[id^='PreAppQuestions.Internalexternal']"
    privacy_field: str = "AcceptPrivacyPolicy"
    privacy_checkbox: str = "#PreAppQuestions\\.AcceptPrivacyPolicy"
    continue_button: str = "#PreAppQuestions\\.Continue"
    # Shown instead of the form once a draft exists for the job.
    continue_draft_heading: str = "Continue your application"
    # On the advert of a job that has closed, perhaps before its date (seen 2026-12-27).
    closed_date: str = "main .status-date"
    closed_wording: str = "Closed for applications on"


START_APPLICATION = StartApplicationSelectors()


# Every Trac form is made of these blocks (seen on the start questions, "Getting started",
# the sign-in and the search forms).
@dataclass(frozen=True)
class FormSelectors:
    content: str = "main, #main-content"
    block_class: str = "form-widget-container"
    date_class: str = "core-widget-datetime"
    label: str = ".form-label, .col-form-label"
    required_mark: str = ".required-suffix"
    help: str = ".form-help, .form-text, .help-text"


FORM = FormSelectors()


# The application form (discovered 2026-12-23). One page lists every section; "Open" loads a
# section's questions into the same page, without changing the address.
@dataclass(frozen=True)
class ApplicationFormSelectors:
    url_template: str = (
        BASE_URL + "/application/{application_id}?CandidateTask=DraftApplicationTask"
    )
    # id: "blk_6806_ApplicationForm.Edit_Fieldset_supportinginfo"; the number varies.
    open_button: str = "input[type='button'][id*='.Edit_Fieldset_']"
    open_button_for: str = "input[type='button'][id$='.Edit_Fieldset_{name}']"
    row: str = ".list-group-item"
    row_caption: str = ".field-caption"
    # The open section is a form of its own; its row says whether Trac has all it needs.
    edit_form: str = "#EditAppFieldset"
    save_button: str = "#EditAppFieldset\\.Submit"
    field_error: str = ".invalid-feedback:not(.hide)"
    row_complete: str = "fieldset-complete"
    complete_buttons: str = "input[type='button'][id*='.Complete_Section_']"
    # Once a group of sections is marked complete, its "Open" buttons go. "Edit section" brings
    # them back, and the answers are on the page to read (seen 2026-12-27), with ids such as
    # "FieldsetAnswerspersdetails.personal-town_rodisplay" for "EditAppFieldset.personal-town".
    reopen_buttons: str = "input[type='button'][id*='.Edit_Section_']"
    shown_answer: str = ".fieldset-answers [id^='FieldsetAnswers'][id$='_rodisplay']"
    # Opens a window, "Confirm submission of application" (seen 2026-12-27), with the buttons
    # "Yes, I have checked my answers" (#SubmitApplication.Submit) and "No, not yet". The button
    # is found by what it says (form_filler.last_button), in case other forms word it differently.
    submit_button: str = "input[type='button'][id$='.SubmitEntireApp']"
    last_button_text: re.Pattern[str] = re.compile(
        r"(?:yes,? )?(?:i )?(?:confirm|submit|send)(?: (?:and|&) (?:submit|send))?"
        r"(?: (?:my|your|this|the))?(?: application)?(?: now)?"
        r"|yes,? i have checked my answers",
        re.IGNORECASE,
    )
    # Placeholder wording. Only ends the wait: the summary page decides if it was sent. The form
    # itself says "thank you for applying", so only wording that wasn't there before counts.
    sent_text: re.Pattern[str] = re.compile(
        r"application (?:has been |was )?(?:successfully )?submitted"
        r"|thank you for (?:applying|your application|submitting)",
        re.IGNORECASE,
    )


APPLICATION_FORM = ApplicationFormSelectors()


@dataclass(frozen=True)
class AdvertSelectors:
    # apps.trac.jobs, then healthjobsuk.com. (Trac's logo is an h1 too.)
    titles: tuple[str, ...] = (
        "h1.app-vac-title",
        "h2:not(.visually-hidden):not(.hj-box-heading):not(.employer-title)",
    )
    employer: str = ".employer-title"
    person_spec_heading: str = "Person specification"
    section_headings: tuple[str, ...] = (
        "Job overview",
        "Advert",
        "Main duties of the job",
        "Working for our organisation",
        "Detailed job description and main responsibilities",
        "Applicant requirements",
        "Person specification",
    )
    document_link: str = "a[href*='/documents?']"


ADVERT = AdvertSelectors()


@dataclass(frozen=True)
class GettingStartedSelectors:
    form: str = "#SelectStartingSource"
    source_radio_name: str = "SelectStartingSource_SelectSource"
    source_online_cv: str = "OnlineCV"
    source_recent_application: str = "AppForm"
    source_blank: str = "BlankForm"
    # Options are previous applications, newest first; value = Trac application ID, text ends
    # "(Date submitted 13-Dec-2026 05:23)".
    previous_application_select: str = "#SelectStartingSource\\.PreviousAppID"
    launch_button: str = "#SelectStartingSource\\.Submit"


GETTING_STARTED = GettingStartedSelectors()


# --------------------------------------------------------------------------- one application
#
# The "Application summary" page (/application/<id>). The header markup was discovered on a
# draft (2026-12-21) and matches the My applications cards.


@dataclass(frozen=True)
class ApplicationPageSelectors:
    url_template: str = BASE_URL + "/application/{application_id}"
    header: str = ".application-header"
    status: str = ".application-header .desktop-status .status"
    reference: str = ".application-header .reference"
    reference_value: str = ".ref-id"
    title: str = ".application-header .app-vac-title"
    status_date: str = ".application-header .status-date"
    content: str = "main, #main-content"
    # Discovered 2026-12-22. The link answers with the submitted form as a file, so it is
    # fetched, never opened as a page. ("View application" beside it is a script button.)
    download_link: str = "a[href*='DownloadApp']"
    # The history gives this only for applications that were really submitted. A draft whose
    # vacancy closed is listed as "Deadline passed" and has no such line.
    submission_date_pattern: str = r"Submission date:?\s*(\d{1,2}-[A-Za-z]{3,9}-\d{4})"
    # Links that look like documents attached to the application.
    document_href_pattern: str = (
        r"(\.(pdf|docx?|rtf|odt|txt|jpe?g|png)(\?|$))|download|attachment|document|/file"
    )


APPLICATION_PAGE = ApplicationPageSelectors()
