"""Put an approved application into its draft on Trac, and send it (§6 step 9).

Every section is opened and compared with what the applicant approved. Only answers that are
missing are filled in; anything on Trac that the applicant didn't approve stops the work.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from bs4 import BeautifulSoup
from playwright.sync_api import Error as BrowserError

from tracpilot import paths
from tracpilot.db import POST_SUBMISSION, AppStatus
from tracpilot.reconcile.status_sync import TRAC_STATUS_MAP
from tracpilot.trac.form_reader import (
    FormField,
    FormNotShown,
    page_state,
    read_form,
    section_names,
    wait_until_open,
)
from tracpilot.trac.selectors import APPLICATION_FORM as APP
from tracpilot.trac.selectors import APPLICATION_PAGE
from tracpilot.trac.session import mask_locators, save_evidence

if TYPE_CHECKING:
    from playwright.sync_api import Page

    from tracpilot.trac.session import Navigator


class CannotSubmit(RuntimeError):
    """The application wasn't sent. The message says why."""


class NotPressed(CannotSubmit):
    """Everything is filled in, but nobody pressed Trac's last button."""


class AlreadySent(RuntimeError):
    """Trac says this application was submitted before."""

    def __init__(self, status: AppStatus, wording: str) -> None:
        super().__init__(f"Trac already lists this application as {wording}.")
        self.status, self.wording = status, wording


class FormChanged(RuntimeError):
    """The form asks something, or holds an answer, that the applicant hasn't approved."""

    def __init__(self, section: str, fields: list[FormField], why: str) -> None:
        super().__init__(f"{section}: {why}")
        self.section, self.fields = section, fields


@dataclass
class Approved:
    """What the applicant approved, by Trac's name for each question."""

    values: dict[str, str]
    from_trac: set[str]  # answers Trac copied, which must still be the same
    known: dict[str, bool]  # every question on the form as it was read: was it shown?
    dismissed: set[str] = field(default_factory=set)  # labels of questions left empty
    wait_seconds: float = 20
    steady_seconds: float = 1.5
    found: set[str] = field(default_factory=set)  # questions seen on Trac while filling in


def _same(a: str | None, b: str | None) -> bool:
    return " ".join((a or "").split()) == " ".join((b or "").split())


# --------------------------------------------------------------------------- which application


def header_status(html: str) -> str | None:
    node = BeautifulSoup(html, "html.parser").select_one(APPLICATION_PAGE.status)
    text = " ".join(node.get_text(" ").split()) if node else ""
    return re.sub(r"^application status:\s*", "", text, flags=re.IGNORECASE) or None


def sent_status(wording: str | None) -> AppStatus | None:
    status = TRAC_STATUS_MAP.get((wording or "").casefold())
    return status if status in POST_SUBMISSION else None


def check_right_application(html: str, application_id: str, vacancy_id: str) -> None:
    """The page is the draft of this job, and it hasn't been sent."""
    soup = BeautifulSoup(html, "html.parser")
    references = [
        n.get_text(" ").split()[-1] for n in soup.select(APPLICATION_PAGE.reference) if n.text
    ]
    wording = header_status(html)
    if application_id not in references or not any(
        r.rpartition("-")[2] == vacancy_id for r in references
    ):
        raise CannotSubmit("Trac opened a different application, so nothing was changed.")
    if status := sent_status(wording):
        raise AlreadySent(status, wording or "")
    if (wording or "").casefold() != "draft":
        raise CannotSubmit(f"Trac lists this application as '{wording}', not as a draft.")


# --------------------------------------------------------------------------- filling in

# What is in a control now. The page's HTML only has what Trac sent.
_CURRENT = """els => els.map(e => ['radio', 'checkbox'].includes(e.type)
    ? (e.checked ? e.value : null) : e.value).filter(v => v !== null).join(',')"""


def current(page: Page, item: FormField) -> str:
    if item.type == "date" and item.parts:
        chosen = {p.name: page.locator(p.locator).input_value() for p in item.parts}
        order = [n for n in ("year", "month", "day") if n in chosen]
        return "-".join(chosen[n].zfill(2) for n in order)
    return page.locator(item.locator).evaluate_all(_CURRENT)


def set_value(page: Page, item: FormField, value: str) -> None:
    if item.type == "date" and item.parts:
        given = dict(zip(("year", "month", "day"), value.split("-"), strict=False))
        for part in item.parts:
            option = next((v for v in part.values if int(v) == int(given.get(part.name, 0))), None)
            if option is None:
                raise CannotSubmit(f"Trac doesn't offer {value} for: {item.label}")
            page.locator(part.locator).select_option(option)
    elif item.type == "select":
        page.locator(item.locator).select_option(value)
    elif item.type in ("radio", "checkbox"):
        wanted = value.split(",")
        for box in page.locator(item.locator).all():
            chosen = (box.get_attribute("value") or "on") in wanted
            if chosen or item.type == "checkbox":
                box.set_checked(chosen)
    elif item.type == "file":
        raise CannotSubmit(f"The form asks for a file: {item.label}")
    else:
        page.locator(item.locator).fill(value)


def _wanted(item: FormField, approved: Approved) -> str | None:
    if item.is_declaration:  # approving the application is agreeing to it
        return item.options[0].value
    return approved.values.get(item.id)


def _check_question(title: str, item: FormField, approved: Approved, fields) -> None:
    """Stop if this question, or the answer on Trac, isn't what the applicant approved."""
    wanted = _wanted(item, approved)
    if item.is_declaration:
        if item.id not in approved.known:
            raise FormChanged(title, fields, f"there is a new declaration: {item.label}")
    elif wanted is None:
        if item.value:
            raise FormChanged(title, fields, f"Trac has an answer you haven't seen: {item.label}")
        asks = item.required or (
            item.type in ("select", "radio") and not approved.known.get(item.id, False)
        )
        if asks and item.label not in approved.dismissed:
            raise FormChanged(title, fields, f"there is another question: {item.label}")
    elif item.id in approved.from_trac and not _same(item.value, wanted):
        raise FormChanged(title, fields, f"the answer on Trac has changed: {item.label}")


def fill_section(page: Page, title: str, already: set[str], approved: Approved) -> bool:
    """Fill in the open section. Returns whether anything was changed."""

    def read() -> list[FormField]:
        return [f for f in read_form(page.content()).fields if f.id not in already]

    changed = False
    done: set[str] = set()
    fields = read()
    while item := next((f for f in fields if f.visible and f.id not in done), None):
        done.add(item.id)
        _check_question(title, item, approved, fields)
        wanted = _wanted(item, approved)
        if wanted is not None and not _same(current(page, item), wanted):
            set_value(page, item, wanted)
            changed = True
            page.wait_for_timeout(250)
            fields = read()  # an answer can bring up another question
    approved.found |= {f.id for f in fields}
    shown = [f for f in fields if f.visible]
    for item in shown:
        wanted = _wanted(item, approved)
        if wanted is not None and not _same(current(page, item), wanted):
            raise CannotSubmit(f"{title}: Trac didn't accept the answer to: {item.label}")
    return changed


def screenshot(page: Page, folder: Path, name: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(folder / f"{name}.png"), full_page=True, mask=mask_locators(page))


def _errors(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    return [
        " ".join(n.get_text(" ").split())
        for n in soup.select(APP.edit_form + " " + APP.field_error)
        if n.get_text(strip=True)
    ]


def _save_section(nav: Navigator, title: str, wait_seconds: float) -> None:
    page = nav.page
    nav.pause()
    page.locator(APP.save_button).click()
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        page.wait_for_timeout(200)
        try:
            if page_state(page) == "busy":
                continue
            closed, html = page.locator(APP.edit_form).count() == 0, page.content()
        except BrowserError:  # the page is being replaced
            continue
        if closed:
            nav.settle(paused=True)
            return
        if found := _errors(html):
            raise CannotSubmit(f"{title}: Trac didn't save the section. {' '.join(found)[:300]}")
    raise CannotSubmit(f"{title}: Trac didn't confirm that the section was saved.")


def _incomplete(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    out = []
    for button in soup.select(APP.open_button):
        row = button.find_parent(class_=APP.row.removeprefix("."))
        if row and APP.row_complete not in (row.get("class") or []):
            caption = row.select_one(APP.row_caption)
            out.append(" ".join(caption.get_text(" ").split()) if caption else button["id"])
    return out


def fill_application(
    nav: Navigator,
    application_id: str,
    vacancy_id: str,
    approved: Approved,
    shots: Path,
    say: Callable[[str], None],
) -> None:
    """Fill in and save every section, then mark them complete. Doesn't submit."""
    page = nav.page
    url = APP.url_template.format(application_id=application_id)
    nav.goto(url)
    check_right_application(page.content(), application_id, vacancy_id)
    sections = section_names(page.content())
    if not sections:
        raise FormNotShown("Trac didn't show the application form.")
    for index, (name, title) in enumerate(sections, 1):
        if index > 1:
            nav.goto(url)
        already = {f.id for f in read_form(page.content()).fields}
        incomplete = title in _incomplete(page.content())
        before = page_state(page)
        nav.pause()
        page.locator(APP.open_button_for.format(name=name)).click()
        if not wait_until_open(page, before, approved.wait_seconds, approved.steady_seconds):
            raise CannotSubmit(f"{title}: the section didn't open.")
        nav.settle(paused=True)
        changed = fill_section(page, title, already, approved)
        screenshot(page, shots, f"{index:02d}-{name}")
        if changed or incomplete:
            _save_section(nav, title, approved.wait_seconds)
        say(f"{title}: {'filled in' if changed else 'checked'}")

    if len(approved.values.keys() - approved.found):
        raise CannotSubmit("Some approved answers have no question on Trac any more.")
    nav.goto(url)
    if left := _incomplete(page.content()):
        raise CannotSubmit(f"Trac still lists these sections as incomplete: {', '.join(left)}")
    ids = page.locator(APP.complete_buttons).evaluate_all("els => els.map(e => e.id)")
    for id_ in ids:
        button = page.locator(f'[id="{id_}"]')
        if button.count() and button.is_visible() and button.is_enabled():
            before = page_state(page)
            nav.pause()
            button.click()
            wait_until_open(page, before, approved.wait_seconds, approved.steady_seconds)
            nav.settle(paused=True)
    screenshot(page, shots, "90-complete")
    if not page.locator(APP.submit_button).is_enabled():
        raise CannotSubmit("Everything is filled in, but Trac's Submit button is still off.")


# --------------------------------------------------------------------------- sending it


def read_status(nav: Navigator, application_id: str) -> str | None:
    """Trac's own word on the application, from its summary page."""
    nav.goto(APPLICATION_PAGE.url_template.format(application_id=application_id))
    return header_status(nav.page.content())


def send(
    nav: Navigator,
    application_id: str,
    shots: Path,
    say: Callable[[str], None],
    *,
    wait_seconds: float,
    poll_seconds: float = 2.0,
) -> AppStatus:
    """Open Trac's submit step and wait for the applicant to finish it. Returns the status.

    "Submit application" is pressed once and never again (§9). The step it opens hasn't been
    seen yet, so its button is left to the person at the window, and the pages are kept so
    that it can be added to selectors.py.
    """
    page = nav.page
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    evidence = paths.site_changes_dir() / f"{stamp}-submit-step"
    before = page_state(page)
    nav.pause()
    page.locator(APP.submit_button).click()
    (nav.notify or say)(
        "The application is filled in. Read it in the TracPilot browser window, then press"
        f" Trac's last button there to send it. Waiting up to {round(wait_seconds / 60)} minutes."
    )
    deadline = time.monotonic() + wait_seconds
    seen, count = before, 0
    while time.monotonic() < deadline:
        try:
            page.wait_for_timeout(int(poll_seconds * 1000))
            now = page_state(page)
            if now not in (seen, "busy"):
                seen, count = now, count + 1
                save_evidence(page, evidence, f"{count:02d}")
            wording = header_status(page.content())
            text = page.inner_text("body")
        except BrowserError:
            if page.is_closed():
                raise CannotSubmit(
                    "The browser window was closed. Check on Trac whether the application was"
                    " sent; the next run checks too before doing anything."
                ) from None
            continue  # moving to another page
        if sent_status(wording) or APP.sent_text.search(text):
            break
    screenshot(page, shots, "99-after-submit")
    wording = read_status(nav, application_id)
    if status := sent_status(wording):
        screenshot(page, shots, "99-confirmation")
        return status
    if (wording or "").casefold() == "draft":
        raise NotPressed(
            "Not sent: Trac's last button wasn't pressed. It is filled in and still approved, so"
            " you can send it again."
        )
    raise CannotSubmit(f"The application wasn't sent: Trac lists it as '{wording}'.")
