"""Filling in and sending, against a small stand-in for Trac's form. Nothing real is sent."""

from __future__ import annotations

from contextlib import contextmanager
from html import escape
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.browser import no_pause, offline_page
from tests.test_drafting import Model, draft, layout, output  # noqa: F401
from tests.test_web import Browser, approve, saved, status
from tracpilot import db, submission
from tracpilot.db import AppStatus
from tracpilot.drafting import drafter
from tracpilot.trac import form_filler
from tracpilot.trac.form_reader import FormSchema, read_form
from tracpilot.trac.session import Navigator

APP_ID = "77001"


def block(name: str, label: str, control: str, hidden: bool = False) -> str:
    style = ' style="display:none"' if hidden else ""
    return (
        f'<div class="form-widget-container" id="{name}_container"{style}>'
        f'<label class="form-label" for="{name}">{label}</label>{control}</div>'
    )


REOPEN = """<input type="button" id="b.Edit_Section_All" value="Edit section"
 onclick="location='?reopen=1'">"""


class Trac:
    """The draft as Trac would keep it: answers are stored when a section is saved."""

    reference = ""  # another way of writing the job reference

    def __init__(self) -> None:
        self.answers = {"town": "Leeds", "agree": "Yes"}
        self.complete = {"details", "declaration"}
        self.marked = self.sent = False
        self.status = "Draft"
        self.vacancy = "555"
        self.last_step = "button"  # or "person", "asks", "two", "dialog", "nobody"
        self.refuses = ""  # a section Trac won't save
        self.extra = ""  # a question added since the form was read
        self.posts: list[str] = []
        self.reopened = 0
        self.opened = 0  # times "Submit application" was pressed

    def sections(self) -> dict[str, tuple[str, str]]:
        a = {k: escape(v, quote=True) for k, v in self.answers.items()}

        def text(name: str, label: str) -> str:
            value = a.get(name, "")
            return block(name, label, f'<input id="{name}" name="{name}" value="{value}">')

        def select(name: str, label: str, then: str = "") -> str:
            options = "".join(
                f'<option value="{v}"{" selected" if a.get(name) == v else ""}>{t}</option>'
                for v, t in (("", "Please select..."), ("Y", "Yes"), ("N", "No"))
            )
            show = (
                f"document.getElementById('{then}_container').style.display="
                "this.value=='Y'?'':'none'"
                if then
                else ""
            )
            mark = '<span class="required-suffix">*</span>'
            return block(
                name, label + mark, f'<select id="{name}" name="{name}" onchange="{show}">'
                f"{options}</select>"
            )  # fmt: skip

        tick = "checked" if a.get("agree") else ""
        return {
            "details": ("Personal details", text("town", "Town") + self.extra),
            "convictions": (
                "Convictions",
                select("crb", "Any convictions?", "crb2")
                + block("crb2", "If yes, details", '<input id="crb2" name="crb2">', True),
            ),
            "info": (
                "Supporting information",
                block(
                    "suppinfo",
                    "Supporting information (maximum 60 words)",
                    '<textarea id="suppinfo" name="suppinfo" required>'
                    f"{a.get('suppinfo', '')}</textarea>",
                ),
            ),
            "declaration": (
                "Declaration",
                block(
                    "agree",
                    "I agree to the above declaration",
                    f'<input type="checkbox" id="agree" name="agree" value="Yes" {tick}>',
                ),
            ),
        }

    def to_read(self, section: str) -> str:
        fields = {"details": "town", "convictions": "crb", "info": "suppinfo"}
        name = fields.get(section, "agree")
        text = {"Y": "Yes", "N": "No"}.get(self.answers.get(name, ""), self.answers.get(name, ""))
        return (
            f'<div class="fieldset-answers"><div id="FieldsetAnswers{section}.{name}_rodisplay">'
            f"{escape(text)}</div></div>"
        )

    def page(self, error: str = "") -> str:
        rows = parts = ""
        for name, (title, fields) in self.sections().items():
            state = "fieldset-complete" if name in self.complete else "fieldset-invalid"
            button = (
                f'<input type="button" id="b.Edit_Fieldset_{name}" value="Edit" '
                f"onclick=\"show('{name}')\">"
            )
            if self.marked:  # as on Trac: nothing to open, but the answers can be read
                button = self.to_read(name)
            rows += (
                f'<div class="list-group-item {state}"><span class="field-caption">{title}</span>'
                f"{button}</div>"
            )
            parts += (
                f'<script type="text/x-part" id="t-{name}"><form id="EditAppFieldset" method="post" '  # noqa: E501
                f'action="/application/{APP_ID}?save={name}">{fields}'
                f'<div class="invalid-feedback{"" if error else " hide"}">{error}</div>'
                '<input type="submit" id="EditAppFieldset.Submit" value="Save"></form></script>'
            )
        everything = self.complete == set(self.sections())
        off = "" if everything and self.marked else "disabled"
        step = {
            # As on Trac (seen 2026-12-27).
            "real": '<input type="submit" id="SubmitApplication.Submit"'
            ' value="Yes, I have checked my answers">'
            '<input type="button" id="SubmitApplication.Cancel" value="No, not yet">',
            "button": '<input type="submit" value="Submit application">',
            "asks": '<label><input type="checkbox" name="new"> I also agree</label>'
            "<button>Submit</button>",
            "two": "<button>Submit</button><button>Send application</button>",
        }.get(self.last_step, "")
        after = {
            "person": "setTimeout(() => document.getElementById('last').submit(), 6000);",
            "dialog": "if (confirm('Submit this application?'))"
            " document.getElementById('last').submit();",
        }.get(self.last_step, "")
        return f"""<main id="main-content"><div class="application-header">
<div class="desktop-status"><span class="status">Application status: {self.status}</span></div>
<span class="reference">Ref: {self.reference or f"229-MED-{self.vacancy}"}</span>
<span class="reference">Application ID: {APP_ID}</span></div>
<p>We would like to take this opportunity to thank you for applying.</p>{rows}
<input type="button" id="b.Complete_Section_All" value="Mark section as complete"
 {"" if everything and not self.marked else "disabled"} onclick="location='?mark=1'">
{REOPEN if self.marked else ""}
<input type="button" id="b.SubmitEntireApp" value="Submit application" {off} onclick="last()">
{parts}<div id="open"></div></main><script>
function show(name) {{
  document.getElementById('open').innerHTML = document.getElementById('t-' + name).textContent; }}
function last() {{
  document.getElementById('open').innerHTML = '<p>Send it?</p><form id="last" method="post" '
    + 'action="/application/{APP_ID}?opened=1"><input type="hidden" name="confirm">{step}</form>';
  {after} }}
{f"show('{self.refuses}')" if error else ""}
</script>"""

    def __call__(self, request):
        url = urlsplit(request.url)
        query = parse_qs(url.query)
        if request.method == "POST":
            form = parse_qs(request.post_data or "")
            if "opened" in query:
                self.opened += 1
                self.sent, self.status = True, "Submitted"
                return 200, "<main>Thank you for your application</main>"
            name = query["save"][0]
            self.posts.append(name)
            if name == self.refuses:
                return 200, self.page("This answer is too long.")
            self.answers |= {k: v[0] for k, v in form.items()}
            self.complete.add(name)
        elif "reopen" in query:
            self.marked, self.reopened = False, self.reopened + 1
        elif "mark" in query:
            self.marked = True
        return 200, self.page()


@pytest.fixture
def trac() -> Trac:
    return Trac()


@pytest.fixture
def approved(layout, trac) -> Browser:
    """An approved application whose form was read from the stand-in."""
    folder = drafter.job_folder(layout, "555")
    schema = FormSchema(application_id=APP_ID)
    for title, fields in trac.sections().values():
        section = read_form(f"<main><h2>{title}</h2>{fields}</main>").sections[0]
        schema.sections.append(section)
    (folder / "form_schema.json").write_text(schema.model_dump_json(), "utf-8")
    draft(layout, Model(output("I treated acutely unwell adults.")))
    browser = Browser(layout)
    browser.post(
        "/review/555/answers", {"n": "1", "question:1": "Any convictions?", "answer:1": "No"}
    )
    approve(browser)
    assert status(layout) == "approved"
    return browser


def run(layout, trac, *, send: bool = True, wait: float = 5):
    said: list[str] = []
    with offline_page(trac) as page, db.open_db(layout.db_path) as conn:
        nav = Navigator(page, pause=no_pause, cookie_wait_ms=0)
        outcome = submission.submit_one(
            nav, layout, conn, "555", said.append,
            send=send, wait_seconds=wait, section_wait=3, steady=0.2, find_seconds=1,
        )  # fmt: skip
    return outcome, said


def row(layout):
    with db.open_db(layout.db_path) as conn:
        return dict(db.get_application(conn, 1))


def test_fill_only_fills_what_is_missing_and_sends_nothing(approved, layout, trac) -> None:
    outcome, said = run(layout, trac, send=False)
    assert outcome.result == "filled", outcome.message
    assert trac.posts == ["convictions", "info"]  # complete sections aren't saved again
    assert trac.answers["crb"] == "N" and trac.answers["town"] == "Leeds"
    assert trac.answers["suppinfo"] == "I treated acutely unwell adults."
    assert trac.marked and not trac.sent and trac.opened == 0
    assert status(layout) == "approved" and "Personal details: checked" in said

    # Doing it again finds everything in place, then sends it.
    outcome, _ = run(layout, trac)
    assert outcome.result == "sent", outcome.message
    assert trac.opened == 1 and len(trac.posts) == 2
    now = row(layout)
    assert (now["status"], now["trac_application_ref"]) == ("submitted", APP_ID)
    assert now["submitted_at"]
    folder = drafter.job_folder(layout, "555")
    shots = {p.name for p in (folder / "screenshots").iterdir()}
    assert {"01-details.png", "90-complete.png", "99-confirmation.png"} <= shots
    text = (folder / "application.md").read_text("utf-8")
    assert "Leeds" in text and "I treated acutely" in text

    assert trac.reopened == 0  # it only had to be read

    # And a third time does nothing at all.
    assert run(layout, trac)[0].result == "not_sent" and trac.opened == 1


def test_a_complete_section_with_another_answer_is_corrected(approved, layout, trac) -> None:
    run(layout, trac, send=False)
    trac.answers["suppinfo"] = "An older statement."
    outcome, _ = run(layout, trac)
    assert outcome.result == "sent", outcome.message
    assert trac.reopened == 1 and trac.answers["suppinfo"] == "I treated acutely unwell adults."


def test_comparing_with_the_answers_trac_shows() -> None:
    mine = form_filler.Approved(
        values={
            "EditAppFieldset.start": "2021-09", "EditAppFieldset.expiry": "2028-05-25",
            "EditAppFieldset.body.Select": "7", "EditAppFieldset.text": "Yes, I  did",
            "EditAppFieldset.unshown": "1",
        },
        from_trac={"EditAppFieldset.unshown"},
        known={"EditAppFieldset.hidden": False, "EditAppFieldset.seen": True},
        shown={"EditAppFieldset.body.Select": "GMC"},
        declarations={"EditAppFieldset.agree"},
    )  # fmt: skip
    trac = {
        "start": "September 2021", "expiry": "25/05/2028", "body": "GMC", "text": "Yes, I did",
        "hidden": "No", "agree": "Yes", "seen": "",
    }  # fmt: skip
    assert form_filler.differences(trac, mine) == []
    assert form_filler.differences(trac | {"start": "October 2021"}, mine)
    assert form_filler.differences(trac | {"seen": "Something"}, mine) == ["seen"]
    assert form_filler.differences(trac | {"new": "Something"}, mine) == ["new"]
    del trac["text"]
    assert form_filler.differences(trac, mine) == ["EditAppFieldset.text"]


def test_trac_wording_before_sending_is_not_proof_of_sending(approved, layout, trac) -> None:
    """Every form thanks the applicant for applying, long before it is sent."""
    trac.last_step = "real"
    outcome, said = run(layout, trac)
    assert outcome.result == "sent", outcome.message
    assert trac.opened == 1 and "Pressing Trac's last button" in said


def test_sends_after_the_browsers_own_question(approved, layout, trac) -> None:
    trac.last_step = "dialog"
    assert run(layout, trac)[0].result == "sent" and trac.opened == 1


def test_a_person_can_finish_an_unknown_last_step(approved, layout, trac) -> None:
    trac.last_step = "person"
    outcome, said = run(layout, trac, wait=15)
    assert outcome.result == "sent" and any("Finish it" in m for m in said)


@pytest.mark.parametrize("step", ["nobody", "asks", "two"])
def test_an_unknown_last_step_is_never_guessed(step, approved, layout, trac) -> None:
    trac.last_step = step
    outcome, said = run(layout, trac, wait=6)
    assert outcome.result == "waiting" and "still approved" in outcome.message
    assert status(layout) == "approved"  # so it can simply be tried again
    assert any("Finish it in the TracPilot browser" in m for m in said)
    assert not trac.sent and row(layout)["submitted_at"] is None


def test_closing_the_window_is_not_a_crash(approved, layout, trac) -> None:
    trac.last_step = "nobody"
    with offline_page(trac) as page, db.open_db(layout.db_path) as conn:

        def say(message: str) -> None:
            if "Finish it" in message:
                page.close()

        nav = Navigator(page, pause=no_pause, cookie_wait_ms=0)
        outcome = submission.submit_one(
            nav, layout, conn, "555", say,
            send=True, wait_seconds=8, section_wait=3, steady=0.2, find_seconds=1,
        )  # fmt: skip
    assert outcome.result == "failed" and "window was closed" in outcome.message


def test_already_sent_is_recorded_and_not_sent_again(approved, layout, trac) -> None:
    trac.status = "Submitted"
    outcome, _ = run(layout, trac)
    assert outcome.result == "sent" and trac.posts == [] and trac.opened == 0
    assert status(layout) == "submitted"


def test_every_approved_answer_must_be_found(approved, layout, trac) -> None:
    trac.extra = ""
    original = trac.sections

    def without_town():
        return original() | {"details": ("Personal details", block("x", "Town", "<input id=x>"))}

    trac.sections = without_town
    outcome, _ = run(layout, trac)
    assert outcome.result == "failed" and "no question on Trac" in outcome.message
    assert trac.opened == 0


@pytest.mark.parametrize("change", ["answer", "question", "vacancy", "refused", "closed"])
def test_stops_when_something_is_not_as_approved(change, approved, layout, trac) -> None:
    expected = "needs_input"
    if change == "answer":
        trac.answers["town"] = "York"
    elif change == "question":
        trac.extra = block("new", "New question", '<input id="new" name="new" required>')
    elif change == "vacancy":
        trac.vacancy, expected = "999", "failed"
    elif change == "refused":
        trac.refuses, expected = "info", "failed"
    else:
        with db.open_db(layout.db_path) as conn, conn:
            conn.execute("UPDATE jobs SET closing_date = '2020-01-01'")
        expected = "not_sent"
    outcome, _ = run(layout, trac)
    assert outcome.result == expected, outcome.message
    assert trac.opened == 0 and not trac.sent
    if change == "refused":
        assert "too long" in outcome.message
        assert "too long" in approved.get("/review/555").text  # shown to the applicant
    if change == "question":  # now asked in the review page
        assert "New question" in [m.question for m in saved(layout).missing_info] or (
            "New question" in approved.get("/review/555").text
        )
    if expected == "needs_input":
        assert saved(layout).approved_at is None and status(layout) != "approved"


def test_an_unapproved_draft_is_never_opened(approved, layout, trac) -> None:
    approved.post("/review/555/save", {"statement": "Something else entirely."})
    outcome, _ = run(layout, trac)
    assert outcome.result == "not_sent" and "isn't approved" in outcome.message
    assert trac.posts == []


def test_daily_limit(approved, layout) -> None:
    from tracpilot.config import Settings

    settings = Settings()
    settings.limits.max_submissions_per_day = 1
    with db.open_db(layout.db_path) as conn:
        assert submission.left_for_now(conn, settings) == 1
        with conn:
            conn.execute("UPDATE applications SET submitted_at = ?", (db.now_iso(),))
        assert submission.left_for_now(conn, settings) == 0


# --------------------------------------------------------------------------- command and page


def test_submit_command(approved, layout, monkeypatch) -> None:
    from typer.testing import CliRunner

    from tracpilot import cli, paths

    paths.write_data_dir(layout.root)

    @contextmanager
    def signed_in(*_a, **_k):
        yield None

    calls = []

    def fake(_nav, _layout, _conn, vacancy, _say, *, send, **_k):
        calls.append((vacancy, send))
        return submission.Outcome("filled" if not send else "failed", "Trac said no")

    monkeypatch.setattr(cli, "_signed_in_trac", signed_in)
    monkeypatch.setattr(submission, "submit_one", fake)
    invoke = CliRunner().invoke
    assert invoke(cli.app, ["submit", "--id", "1"]).exit_code == 1
    assert calls == []
    assert invoke(cli.app, ["submit", "--id", "555", "--fill-only"]).exit_code == 0
    assert invoke(cli.app, ["submit"]).exit_code == 1  # it failed, and says so
    assert calls == [("555", False), ("555", True)]


def test_send_from_the_page(approved, layout, monkeypatch) -> None:
    import time

    @contextmanager
    def session(notify):
        notify("Type the code from your email.")
        yield None

    browser = Browser(layout, session)
    outcomes = [submission.Outcome("failed", "Trac was down"), submission.Outcome("sent", "Done.")]
    monkeypatch.setattr(submission, "submit_one", lambda *_a, **_k: outcomes.pop(0))

    def wait() -> str:
        for _ in range(200):
            if browser.app.state.sending.running is None:
                break
            time.sleep(0.02)
        return browser.get("/review/555/sending").text

    assert "Send this application" in browser.get("/review/555").text
    browser.post("/review/555/send")
    assert "Not sent." in wait() and "Trac was down" in browser.get("/review/555").text
    browser.post("/review/555/send")
    assert "Done." in wait()
    assert list(layout.applications.glob("*/outcome.json"))  # kept with the application too
    # An unapproved draft can't be sent, whatever the browser asks for.
    browser.post("/review/555/save", {"statement": "Changed."})
    browser.post("/review/555/send")
    assert "Approve this application first" in wait()


def test_approve_and_send(approved, layout, monkeypatch) -> None:
    import re

    started = []

    @contextmanager
    def session(_notify):
        started.append(1)
        yield None

    monkeypatch.setattr(
        submission, "submit_one", lambda *_a, **_k: submission.Outcome("sent", "Done.")
    )
    browser = Browser(layout, session)
    browser.post("/review/555/save", {"statement": "I treated unwell adults."})
    page = browser.get("/review/555").text
    version = re.search(r'name="version" value="(\w+)"', page)[1]
    browser.post("/review/555/approve", {"then": "send", "version": version})
    assert started == []  # the box wasn't ticked
    browser.post("/review/555/approve", {"agree": "yes", "then": "send", "version": version})
    for _ in range(200):
        if browser.app.state.sending.running is None:
            break
        __import__("time").sleep(0.02)
    assert started == [1] and status(layout) == AppStatus.APPROVED  # (sending was faked)


@pytest.mark.parametrize(
    ("reference", "job_ref", "same"),
    [
        ("229-MED-8443194", None, True),
        ("259-MED8523768NUH-HEE", None, True),  # seen 2026-12-27
        ("110-MD591-1226", "110-MD591-1226", True),
        ("ED 12 / 26", "ED 12 /26", True),
        ("110-MD591-1227", "110-MD591-1226", False),
        ("229-MED-18443194", None, False),
        ("110-MD591-1226", None, False),
    ],
)
def test_right_application_whatever_the_reference_looks_like(reference, job_ref, same) -> None:
    page = f"""<div class="application-header"><div class="desktop-status">
    <span class="status">Application status: Draft</span></div>
    <span class="reference">Ref: {reference}</span>
    <span class="reference">Application ID: 42</span></div>"""
    vacancy = "8523768" if "8523768" in reference else "8443194"
    if same:
        form_filler.check_right_application(page, "42", vacancy, job_ref)
        with pytest.raises(form_filler.CannotSubmit, match="different application"):
            form_filler.check_right_application(page, "43", vacancy, job_ref)
    else:
        with pytest.raises(form_filler.CannotSubmit, match="different application"):
            form_filler.check_right_application(page, "42", vacancy, job_ref)
