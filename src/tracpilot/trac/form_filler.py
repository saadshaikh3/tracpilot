"""Put an approved application into its draft on Trac, and send it (§6 step 9).

Every section is opened and compared with what the applicant approved. Only answers that are
missing are filled in; anything on Trac that the applicant didn't approve stops the work.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, datetime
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
    from playwright.sync_api import Dialog, Locator, Page

    from tracpilot.trac.session import Navigator


MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)  # fmt: skip


class CannotSubmit(RuntimeError):
    """The application wasn't sent. The message says why."""


class NotPressed(CannotSubmit):
    """Everything is filled in, but Trac's last step wasn't finished."""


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
    job_ref: str | None = None  # as the advert gives it
    wait_seconds: float = 20
    steady_seconds: float = 1.5
    found: set[str] = field(default_factory=set)  # questions seen on Trac while filling in
    shown: dict[str, str] = field(default_factory=dict)  # the answers as a person reads them
    declarations: set[str] = field(default_factory=set)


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


def _is_job(reference: str, vacancy_id: str, job_ref: str | None) -> bool:
    """Whether a reference on Trac is this job's. Employers write them their own way, such as
    229-MED-8443194, 259-MED8523768NUH-HEE or 110-MD591-1226, so it is compared with the one
    on the advert. The vacancy number, where it is part of it, is as certain."""

    def plain(text: str) -> str:
        return "".join(text.split()).casefold()

    if job_ref and plain(reference) == plain(job_ref):
        return True
    return re.search(rf"(?<!\d){re.escape(vacancy_id)}(?!\d)", reference) is not None


def check_right_application(
    html: str, application_id: str, vacancy_id: str, job_ref: str | None = None
) -> None:
    """The page is the draft of this job, and it hasn't been sent."""
    soup = BeautifulSoup(html, "html.parser")
    shown = [" ".join(n.get_text(" ").split()) for n in soup.select(APPLICATION_PAGE.reference)]
    # "Ref: ..." and "Application ID: ..."
    references = [text.partition(":")[2].strip() or text for text in shown if text]
    wording = header_status(html)
    if application_id not in references or not any(
        _is_job(r, vacancy_id, job_ref) for r in references if r != application_id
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


def _short(field_id: str) -> str:
    return field_id.removeprefix("EditAppFieldset.")


def shown_answers(html: str) -> dict[str, str]:
    """The answers Trac shows for sections that are marked complete, by question."""
    out = {}
    for node in BeautifulSoup(html, "html.parser").select(APP.shown_answer):
        name = str(node["id"]).partition(".")[2].removesuffix("_rodisplay")
        out[name] = " ".join(node.get_text(" ").split())
    return out


def _as_shown(value: str) -> str:
    """A date as Trac shows it: "September 2021" or "28/05/2028"."""
    try:
        if re.fullmatch(r"\d{4}-\d{2}", value):
            year, month = value.split("-")
            return f"{MONTHS[int(month) - 1]} {year}"
        return f"{date.fromisoformat(value):%d/%m/%Y}"
    except (ValueError, IndexError):
        return value


def differences(answers: dict[str, str], approved: Approved) -> list[str]:
    """Questions whose answer on Trac isn't certainly what the applicant approved."""
    out, expected = [], set()
    for id_, value in approved.values.items():
        name = _short(id_)
        if name not in answers:  # a list with an "other" box is shown as one answer
            name = re.sub(r"\.(?:Select|Other)$", "", name)
        expected.add(name)
        if name not in answers:
            if id_ not in approved.from_trac:  # (Trac leaves out a few of its own)
                out.append(id_)
        elif not any(
            _same(answers[name], a) for a in (approved.shown.get(id_, value), _as_shown(value))
        ):
            out.append(id_)
    # Something on Trac that the applicant hasn't seen. A question that was hidden when the form
    # was read isn't part of the application.
    known = {_short(id_): visible for id_, visible in approved.known.items()}
    fine = expected | {_short(d) for d in approved.declarations}
    return out + [n for n, text in answers.items() if text and n not in fine and known.get(n, True)]


def _reopen(nav: Navigator, url: str, wait_seconds: float) -> None:
    """Press "Edit section" for every group of sections that is marked complete."""
    page = nav.page
    for id_ in page.locator(APP.reopen_buttons).evaluate_all("els => els.map(e => e.id)"):
        button = page.locator(f'[id="{id_}"]')
        if not (button.count() and button.is_visible() and button.is_enabled()):
            continue
        before = page.locator(APP.open_button).count()
        nav.pause()
        button.click()
        deadline = time.monotonic() + wait_seconds
        while time.monotonic() < deadline:
            page.wait_for_timeout(200)
            with suppress(BrowserError):  # the page is being replaced
                if page.locator(APP.open_button).count() > before:
                    break
        else:
            if not nav.find_way(
                "The sections of this application that are marked complete can be changed again:"
                " each has its own button to open it.",
                lambda: bool(section_names(page.content())),
            ):
                raise CannotSubmit("Trac didn't let TracPilot change a section that is complete.")
        nav.settle(paused=True)
    nav.goto(url)


def _open_application(
    nav: Navigator, url: str, application_id: str, vacancy_id: str, job_ref: str | None = None
) -> None:
    """Open the draft. Tries once more if Trac shows something else first."""
    for attempt in (1, 2):
        nav.goto(url)
        html = nav.page.content()
        if BeautifulSoup(html, "html.parser").select_one(APPLICATION_PAGE.reference):
            check_right_application(html, application_id, vacancy_id, job_ref)
            if attempt == 2 or section_names(html) or shown_answers(html):
                return

    def there() -> bool:
        html = nav.page.content()
        ids = [
            n.text for n in BeautifulSoup(html, "html.parser").select(APPLICATION_PAGE.reference)
        ]
        return any(application_id in i for i in ids) and bool(
            section_names(html) or shown_answers(html)
        )

    goal = (
        f"The draft application with ID {application_id} (job reference {job_ref or vacancy_id}) is"
        " open and lists the sections of its form."
    )
    if nav.find_way(goal, there):
        check_right_application(nav.page.content(), application_id, vacancy_id, job_ref)
        return
    raise FormNotShown(
        f'Trac showed another page ("{nav.page.title()}") instead of the application.'
    )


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
    _open_application(nav, url, application_id, vacancy_id, approved.job_ref)
    if page.locator(APP.reopen_buttons).count():
        complete = not section_names(page.content())
        if complete and not differences(shown_answers(page.content()), approved):
            say("Every section is complete, with the answers you approved")
            screenshot(page, shots, "90-complete")
            if page.locator(APP.submit_button).is_enabled():
                return
        say("Opening the completed sections again")
        _reopen(nav, url, approved.wait_seconds)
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


# Buttons on show, with their text and how many questions their form or window still asks.
_BUTTONS = """els => {
  const seen = e => e.checkVisibility({visibilityProperty: true, opacityProperty: true});
  return els.map((e, i) => {
    const box = e.form || e.closest('.modal, [role=dialog]') || document.querySelector('main');
    const asks = [...(box || document).querySelectorAll('input, select, textarea')].filter(q =>
      seen(q) && !['button', 'submit', 'reset', 'image', 'hidden'].includes(q.type));
    return {index: i, id: e.id, text: e.value || e.textContent, asks: asks.length,
            ready: seen(e) && !e.disabled};
  }).filter(b => b.ready); }"""
_ANY_BUTTON = "input[type=submit], input[type=button], button"


def last_button(page: Page) -> Locator | None:
    """The one button that sends the application, or None if that isn't certain.

    A step that asks anything (a new declaration, say) is left to a person: the applicant
    hasn't approved it.
    """
    found = [
        b
        for b in page.locator(_ANY_BUTTON).evaluate_all(_BUTTONS)
        if not b["id"].endswith(".SubmitEntireApp")
        and APP.last_button_text.fullmatch(" ".join((b["text"] or "").split()))
    ]
    if len(found) != 1 or found[0]["asks"]:
        return None
    return page.locator(_ANY_BUTTON).nth(found[0]["index"])


def _accept_if_sending(dialog: Dialog) -> None:
    """Trac may ask "are you sure?" in the browser's own box."""
    sure = dialog.type == "confirm" and re.search(r"\b(?:submit|send)", dialog.message, re.I)
    if sure:
        dialog.accept()
    else:
        dialog.dismiss()


def send(
    nav: Navigator,
    application_id: str,
    shots: Path,
    say: Callable[[str], None],
    *,
    wait_seconds: float,
    poll_seconds: float = 2.0,
    find_seconds: float = 30,
    after_seconds: float = 90,
) -> AppStatus:
    """Send the application the applicant approved. Returns its status on Trac.

    "Submit application" and the last button on the step it opens are each pressed once and
    never again (§9). If that step isn't what we expect, the person at the window can finish
    it. Its pages are kept either way, and only Trac's own status says whether it was sent.
    """
    try:
        return _send(
            nav, application_id, shots, say, wait_seconds, poll_seconds, find_seconds, after_seconds
        )
    finally:  # nothing after this may answer "are you sure?" with yes
        nav.page.remove_listener("dialog", _accept_if_sending)


def _send(
    nav: Navigator,
    application_id: str,
    shots: Path,
    say: Callable[[str], None],
    wait_seconds: float,
    poll_seconds: float,
    find_seconds: float,
    after_seconds: float,
) -> AppStatus:
    page = nav.page
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    evidence = paths.site_changes_dir() / f"{stamp}-submit-step"
    page.on("dialog", _accept_if_sending)
    before = page_state(page)
    thanks = len(APP.sent_text.findall(page.inner_text("body")))
    nav.pause()
    page.locator(APP.submit_button).click()
    deadline = time.monotonic() + wait_seconds
    look_until = time.monotonic() + min(find_seconds, wait_seconds)
    seen, count = before, 0
    pressed = asked = False
    while time.monotonic() < deadline:
        try:
            page.wait_for_timeout(int(poll_seconds * 1000))
            now = page_state(page)
            if now not in (seen, "busy"):
                seen, count = now, count + 1
                save_evidence(page, evidence, f"{count:02d}")
            elif now != "busy" and not pressed and not asked:  # the page has settled
                if button := last_button(page):
                    screenshot(page, shots, "95-last-step")
                    say("Pressing Trac's last button")
                    pressed = True
                    deadline = min(deadline, time.monotonic() + after_seconds)
                    button.click()
                elif time.monotonic() > look_until:
                    asked = True
                    (nav.notify or say)(
                        "The application is filled in, but Trac's last step isn't one TracPilot"
                        " knows. Finish it in the TracPilot browser window. Waiting up to"
                        f" {round(wait_seconds / 60)} minutes."
                    )
            wording = header_status(page.content())
            text = page.inner_text("body")
        except BrowserError:
            if page.is_closed():
                raise CannotSubmit(
                    "The browser window was closed. Check on Trac whether the application was"
                    " sent; the next run checks too before doing anything."
                ) from None
            continue  # moving to another page
        if sent_status(wording) or len(APP.sent_text.findall(text)) > thanks:
            break
    screenshot(page, shots, "99-after-submit")
    wording = read_status(nav, application_id)
    if status := sent_status(wording):
        screenshot(page, shots, "99-confirmation")
        return status
    if (wording or "").casefold() == "draft":
        why = "Trac didn't accept it" if pressed else "Trac's last step wasn't finished"
        raise NotPressed(
            f"Not sent: {why}. It is filled in and still approved, so it can be sent again."
        )
    raise CannotSubmit(f"The application wasn't sent: Trac lists it as '{wording}'.")
