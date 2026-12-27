"""Starting an application on a small stand-in for Trac. Nothing real is started."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.browser import no_pause, offline_page
from tests.test_drafting import Model, layout, output  # noqa: F401
from tests.test_submission import APP_ID, Trac, block
from tracpilot import applying, db
from tracpilot.config import Settings
from tracpilot.drafting import drafter, edit
from tracpilot.profile import answers
from tracpilot.trac import start_application
from tracpilot.trac.session import Navigator

P = "PreAppQuestions"
MARK = '<span class="required-suffix">*</span>'


def _select(name: str, label: str, options: dict[str, str]) -> str:
    items = "".join(f'<option value="{v}">{t}</option>' for v, t in options.items())
    return block(
        f"{P}.{name}",
        label + MARK,
        f'<select id="{P}.{name}" name="{P}_{name}"><option value="">Please select...</option>'
        f"{items}</select>",
    )


class NewJob(Trac):
    """The advert, the questions before the form, "Getting started", then the form."""

    def __init__(self) -> None:
        super().__init__()
        self.started = self.launched = self.closed = False
        self.asked: dict = {}
        self.source: dict = {}
        self.error = self.closed_note = ""

    def advert(self) -> str:
        if self.closed:
            return f"<main><h1>Specialty Doctor</h1>{self.closed_note}</main>"
        if self.started:
            return (
                "<main><h2>Continue your application</h2>"
                f'<a href="/application/{APP_ID}?_ts=1">Continue</a></main>'
            )
        yes_no = {"1": "Yes", "0": "No"}
        tick = (
            f'<input type="checkbox" id="{P}.AcceptPrivacyPolicy" name="{P}_AcceptPrivacyPolicy"'
            ' value="1">'
        )
        return (
            f'<main><form id="{P}" method="post" action="/job-advert/555">'
            + _select("Internal", "Are you currently an employee of Wye NHS Trust?", yes_no)
            + _select("Q1", "Do you have Primary MRCEM?", yes_no)
            + block(f"{P}.AcceptPrivacyPolicy", f"I agree to the privacy notice{MARK}", tick)
            + f'<div class="invalid-feedback">{self.error}</div>'
            f'<input type="submit" id="{P}.Continue" value="Continue"></form></main>'
        )

    def getting_started(self) -> str:
        name = "SelectStartingSource"
        radios = "".join(
            f'<input type="radio" name="{name}_SelectSource" id="r{v}" value="{v}">'
            f'<label for="r{v}">{v}</label>'
            for v in ("OnlineCV", "AppForm", "BlankForm")
        )
        previous = (
            f'<select id="{name}.PreviousAppID" name="{name}_PreviousAppID">'
            '<option value="30">Never submitted</option><option value="20">Submitted</option>'
            "</select>"
        )
        return (
            f'<main><form id="{name}" method="post" action="/application/{APP_ID}?launch=1">'
            + block(f"{name}.SelectSource", "How would you like to start?", radios)
            + block(f"{name}.PreviousAppID", "Recent applications", previous)
            + f'<input type="submit" id="{name}.Submit" value="Launch application"></form></main>'
        )

    def __call__(self, request):
        url = urlsplit(request.url)
        form = parse_qs(request.post_data or "")
        go = f"<script>location.replace('/application/{APP_ID}')</script>"
        if url.path.startswith("/job-advert/"):
            if request.method == "POST":
                self.asked = form
                if self.error:
                    return 200, self.advert()
                self.started = True
                return 200, go
            return 200, self.advert()
        if "launch" in parse_qs(url.query) and request.method == "POST":
            self.source, self.launched = form, True
            return 200, go
        if not self.launched:
            return 200, self.getting_started()
        return super().__call__(request)


@pytest.fixture
def new_job(layout):
    """The job has been read, but its form hasn't."""
    folder = drafter.job_folder(layout, "555")
    (folder / "form_schema.json").unlink()
    with db.open_db(layout.db_path) as conn:
        db.upsert_job(conn, "555", title="Specialty Doctor", trust="Wye")
        for ref, where in (("20", "applications/old"), ("30", "")):
            conn.execute(
                "INSERT INTO trac_imports (application_id, title, status_raw, archive_dir,"
                " imported_at) VALUES (?, 'x', 'Unsuccessful', ?, 'x')",
                (ref, where),
            )
        conn.commit()
    return NewJob()


def open_form(layout, trac, **settings) -> str:
    options = Settings(**({"trac_privacy_accepted": True} | settings))
    with offline_page(trac) as page, db.open_db(layout.db_path) as conn:
        nav = Navigator(page, pause=no_pause, cookie_wait_ms=0)
        return applying.read_job_form(nav, layout, conn, options, "555", section_wait=3, steady=0.2)


def test_starts_from_the_latest_submitted_application(layout, new_job) -> None:
    answers.save(layout.answers_json, "Do you have Primary MRCEM?", "No")
    assert open_form(layout, new_job) == "read"
    # "No" for the employer comes from the profile: the applicant works somewhere else.
    assert new_job.asked == {
        f"{P}_Internal": ["0"],
        f"{P}_Q1": ["0"],
        f"{P}_AcceptPrivacyPolicy": ["1"],
    }
    assert new_job.source["SelectStartingSource_SelectSource"] == ["AppForm"]
    assert new_job.source["SelectStartingSource_PreviousAppID"] == ["20"]
    form, was_read = drafter.load_form(drafter.load_job(layout, "555"))
    assert was_read and form.application_id == APP_ID
    assert [s.title for s in form.sections][:2] == ["Personal details", "Convictions"]
    assert new_job.posts == [] and not new_job.sent  # read only: nothing saved or sent


def test_questions_only_the_applicant_can_answer_come_first(layout, new_job) -> None:
    assert open_form(layout, new_job) == "questions"
    assert not new_job.started and new_job.asked == {}  # nothing was sent to Trac

    model = Model(output("I treated acutely unwell adults."))
    with db.open_db(layout.db_path) as conn:
        made = drafter.draft_application(model, layout, conn, Settings(), "555")
        drafter.save_draft(layout, conn, made)
        assert [m.question for m in made.missing_info] == ["Do you have Primary MRCEM?"]
        assert "MRCEM" not in model.asked[0]  # never put to the drafting model
        space = edit.open_draft(layout, conn, "555")
        edit.answer_question(space, "Do you have Primary MRCEM?", "Yes")
        space.save()
    assert open_form(layout, new_job) == "read"
    assert new_job.asked[f"{P}_Q1"] == ["1"]
    with db.open_db(layout.db_path) as conn:  # that answer isn't part of the form itself
        space = edit.open_draft(layout, conn, "555")
        edit.refresh(space)
        assert not any(v.field_id.startswith(P) for v in space.draft.values)


def test_privacy_notice_is_never_ticked_without_consent(layout, new_job) -> None:
    answers.save(layout.answers_json, "Do you have Primary MRCEM?", "No")
    with pytest.raises(start_application.CannotStart, match="privacy"):
        open_form(layout, new_job, trac_privacy_accepted=False)
    assert not new_job.started


def test_existing_draft_is_continued(layout, new_job) -> None:
    new_job.started = new_job.launched = True
    assert open_form(layout, new_job) == "read"
    assert new_job.asked == {} and new_job.source == {}


def test_problems_say_what_is_wrong(layout, new_job) -> None:
    answers.save(layout.answers_json, "Do you have Primary MRCEM?", "No")
    new_job.error = "Please answer this question"
    with pytest.raises(start_application.CannotStart, match="Please answer this question"):
        open_form(layout, new_job)
    new_job.closed = True
    with pytest.raises(start_application.NotOffered):
        open_form(layout, new_job)


def test_draft_link_outside_the_page_body_is_ignored() -> None:
    menu = '<nav><a href="/application/1">Another job</a></nav>'
    page = f"<main><h2>Continue your application</h2></main>{menu}"
    assert start_application.existing_draft(page) is None
    assert re.fullmatch(r"\d+", APP_ID)


def test_a_job_that_closed_early_says_when() -> None:
    note = """<main><p class="desktop-status status-date"><strong>{}</strong>
    24-Dec-2026 10:12</p></main>"""
    with pytest.raises(start_application.Closed, match="closed on 24 December at 10:12"):
        start_application.check_open(note.format("Closed for applications on:"))
    start_application.check_open(note.format("Closing date:"))
