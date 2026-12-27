"""Start an application on Trac, or find the one already started (§6 step 6).

Answers the questions before the form with facts the applicant has given, chooses what to
start from, and launches the form. Nothing is submitted: this only creates a draft on Trac.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Collection
from contextlib import suppress
from datetime import datetime
from typing import TYPE_CHECKING

from bs4 import BeautifulSoup
from playwright.sync_api import Error as BrowserError

from tracpilot.trac import start_questions
from tracpilot.trac.form_filler import current, set_value
from tracpilot.trac.form_reader import FormField, page_state, read_form, section_names
from tracpilot.trac.selectors import (
    ADVERT_URL_TEMPLATE,
    APPLICATION_FORM,
    GETTING_STARTED,
    START_APPLICATION,
)
from tracpilot.trac.session import site_changed

if TYPE_CHECKING:
    from tracpilot.profile.models import ApplicantProfile
    from tracpilot.trac.session import Navigator

_APPLICATION_LINK = re.compile(r"/application/(\d+)")


class CannotStart(RuntimeError):
    """No application could be started. The message says why."""


class NotOffered(CannotStart):
    """Trac takes no application for this job (any more)."""


class Closed(NotOffered):
    """The advert says the job has closed."""

    def __init__(self, when: datetime | None) -> None:
        day = f" on {when.day} {when:%B at %H:%M}" if when else ""
        super().__init__(f"This job closed{day}. Employers can close a job before its date.")
        self.when = when


class QuestionsFirst(RuntimeError):
    """Trac asks something only the applicant can answer. Nothing was sent to Trac."""

    def __init__(self, questions: list[FormField], privacy: bool) -> None:
        super().__init__("Trac asks questions before the form opens that need your answer.")
        self.questions = questions
        self.privacy = privacy  # the privacy notice hasn't been accepted in setup


def check_open(html: str) -> None:
    """Raise Closed if the advert says the job takes no more applications."""
    for node in BeautifulSoup(html, "html.parser").select(START_APPLICATION.closed_date):
        text = " ".join(node.get_text(" ").split())
        if START_APPLICATION.closed_wording.casefold() not in text.casefold():
            continue
        when = None
        if found := re.search(r"\d{1,2}-[A-Za-z]{3}-\d{4} \d{2}:\d{2}", text):
            with suppress(ValueError):
                when = datetime.strptime(found[0], "%d-%b-%Y %H:%M")
        raise Closed(when)


def existing_draft(html: str) -> str | None:
    """The application already started for this job, from its advert page."""
    soup = BeautifulSoup(html, "html.parser")
    root = soup.select_one("main") or soup
    wanted = START_APPLICATION.continue_draft_heading.casefold()
    for heading in root.find_all(["h2", "h3", "h4"]):
        if " ".join(heading.get_text(" ").split()).casefold() == wanted:
            link = heading.find_next("a", href=_APPLICATION_LINK)
            if link and root in link.parents:
                return _APPLICATION_LINK.search(link["href"])[1]
    return None


def _errors(html: str, form: str) -> str:
    soup = BeautifulSoup(html, "html.parser")
    found = soup.select(f"{form} {APPLICATION_FORM.field_error}")
    return " ".join(" ".join(n.get_text(" ").split()) for n in found)[:300]


def _press_and_wait(
    nav: Navigator, button: str, form: str, arrived: Callable[[str], bool], seconds: float
) -> None:
    """Press a button once and wait for the next page. Never presses it again (§9)."""
    page = nav.page
    nav.pause()
    page.locator(button).click()
    deadline = time.monotonic() + seconds
    html = ""
    while time.monotonic() < deadline:
        page.wait_for_timeout(200)
        try:
            if page_state(page) == "busy":
                continue
            html = page.content()
        except BrowserError:  # moving to the next page
            continue
        if arrived(html):
            nav.settle()
            return
        if found := _errors(html, form):
            raise CannotStart(f"Trac didn't accept the answers: {found}")
    nav.settle(paused=True)  # raises if this is a security check
    if not arrived(page.content()):
        raise site_changed(page, "start-application", "Trac didn't open the next step.")


def _answer_questions(
    nav: Navigator,
    profile: ApplicantProfile,
    given: dict[str, str],
    own: dict[str, str],
    privacy_accepted: bool,
) -> None:
    """Fill in the questions before the form, or raise QuestionsFirst with nothing sent."""
    page = nav.page
    done: set[str] = set()
    while True:
        form = start_questions.read_start_form(page.content())
        found = start_questions.answer(
            form, profile, given, privacy_accepted=privacy_accepted, own=own
        )
        if found.questions:
            private = [q for q in found.questions if START_APPLICATION.privacy_field in q.id]
            asked = [q for q in found.questions if q not in private]
            raise QuestionsFirst(asked, bool(private))
        # An answer can bring up another question, so look again after each one.
        item = next((f for f in form.fields if f.id in found.values and f.id not in done), None)
        if item is None:
            return
        done.add(item.id)
        if current(page, item) != found.values[item.id]:
            set_value(page, item, found.values[item.id])
            page.wait_for_timeout(250)
        if current(page, item) != found.values[item.id]:
            raise CannotStart(f"Trac didn't accept the answer to: {item.label}")


def _launch(nav: Navigator, submitted_ids: Collection[str], seconds: float) -> str:
    """Choose what to start from and open the form. Says what was chosen."""
    page = nav.page
    source, previous = start_questions.choose_source(page.content(), submitted_ids)
    name = GETTING_STARTED.source_radio_name
    page.locator(f"input[name='{name}'][value='{source}']").check()
    if previous:
        page.locator(GETTING_STARTED.previous_application_select).select_option(previous)
    _press_and_wait(
        nav,
        GETTING_STARTED.launch_button,
        GETTING_STARTED.form,
        lambda html: not _getting_started(html) and bool(section_names(html)),
        seconds,
    )
    return "your latest submitted application" if previous else "your Trac online CV"


def _getting_started(html: str) -> bool:
    return bool(read_form(html, GETTING_STARTED.form).fields)


def start(
    nav: Navigator,
    vacancy_id: str,
    *,
    profile: ApplicantProfile,
    given: dict[str, str],
    own: dict[str, str],
    submitted_ids: Collection[str],
    privacy_accepted: bool,
    say: Callable[[str], None] = lambda _m: None,
    wait_seconds: float = 45,
) -> str:
    """The draft on Trac for this job with its form open to be read. Starts one if needed.

    ``given`` holds saved answers by question and ``own`` this job's answers by field ID.
    """
    page = nav.page
    nav.goto(ADVERT_URL_TEMPLATE.format(vacancy_id=vacancy_id))
    html = page.content()
    check_open(html)
    application_id = existing_draft(html)
    if application_id is None:
        if not start_questions.read_start_form(html).fields:
            raise NotOffered(
                "Trac doesn't offer an application for this job. It may have closed, or you may "
                "have applied already."
            )
        _answer_questions(nav, profile, given, own, privacy_accepted)
        _press_and_wait(
            nav,
            START_APPLICATION.continue_button,
            START_APPLICATION.form,
            lambda html: _getting_started(html) or bool(section_names(html)),
            wait_seconds,
        )
        match = _APPLICATION_LINK.search(page.url)
        if match is None:
            raise site_changed(page, "start-application", "Trac didn't show the application's ID.")
        application_id = match[1]
        say("Started a draft on Trac")
    else:
        nav.goto(APPLICATION_FORM.url_template.format(application_id=application_id))
    if _getting_started(page.content()):
        say(f"Opened the form, starting from {_launch(nav, submitted_ids, wait_seconds)}")
    return application_id
