"""Phase 4: adverts, documents, forms and the start questions. The markup follows real pages."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tests.browser import no_pause
from tracpilot import db, paths
from tracpilot.profile import answers
from tracpilot.profile import models as m
from tracpilot.trac import job_page, start_questions
from tracpilot.trac.form_reader import read_form
from tracpilot.trac.session import Navigator

SPEC = """
<div><h3>Person specification</h3><div>
 <div><h4>Qualifications</h4>
  <div><h5>Essential criteria</h5><ul><li>Full registration</li><li>MBBS &amp; ALS</li></ul></div>
  <div><h5>Desirable criteria</h5><ul><li>MRCEM</li></ul></div></div>
 <div><h4>Experience</h4><div><h5>Essential criteria</h5><ul><li>12 months</li></ul></div></div>
</div></div>"""
DOCUMENTS = """<div><h3>Documents</h3><ul>
 <li><a href="/documents?vdoc=1">Job description (PDF)</a></li>
 <li><a href="/documents?vdoc=2">Missing (PDF)</a></li>
 <li><a href="/documents?edoc=9">Privacy Notice</a></li></ul></div>"""
TRAC_ADVERT = f"""<nav><h1><a href="/">Trac</a></h1></nav><main id="main-content">
<h2 class="employer-title">Example NHS Trust</h2>
<dl class="address"><dt>Address</dt><dd>1 Road</dd></dl>
<h1 class="app-vac-title"> Specialty Doctor </h1>
<dl><dt>Contract</dt><dd>Permanent</dd><dt>Hours</dt><dd>Full time</dd></dl>
<div><h3>Job overview</h3><p>First&nbsp;line.</p><ul><li>Point</li></ul></div>
{SPEC}{DOCUMENTS}</main>"""
PUBLIC_ADVERT = f"""<main><dl><dt>Employer</dt><dd>Example NHS Trust</dd>
<dt>Closing</dt><dd>27/12/2026 23:59</dd></dl>
<h2 class="visually-hidden" id="hj-employer-heading-label">Employer heading</h2>
<h2>Specialty Doctor</h2><section><h3>Main duties of the job</h3><p>Duties</p></section>
{SPEC}</main>"""


def test_parse_advert_on_both_sites() -> None:
    advert = job_page.parse_advert(TRAC_ADVERT, "https://apps.trac.jobs/job-advert/123")
    assert (advert.title, advert.employer, advert.vacancy_id) == (
        "Specialty Doctor",
        "Example NHS Trust",
        "123",
    )
    assert advert.details == {"Contract": "Permanent", "Hours": "Full time"}
    assert advert.sections["Job overview"] == "First line.\n- Point"
    assert [(c.group, c.essential, c.text) for c in advert.criteria] == [
        ("Qualifications", True, "Full registration"),
        ("Qualifications", True, "MBBS & ALS"),
        ("Qualifications", False, "MRCEM"),
        ("Experience", True, "12 months"),
    ]
    assert [d.url[-6:] for d in advert.documents] == ["vdoc=1", "vdoc=2"]  # not the edoc
    public = job_page.parse_advert(PUBLIC_ADVERT, "https://www.healthjobsuk.com/x")
    assert (public.title, public.employer) == ("Specialty Doctor", "Example NHS Trust")
    assert public.closing_date == "2026-12-27T23:59"
    assert public.criteria == advert.criteria
    with pytest.raises(job_page.NotAnAdvert):
        job_page.parse_advert("<main><h2>Vacancy closed</h2></main>", "https://x.test/")


@pytest.mark.parametrize("channel", [None, "chromium"])
def test_fetch_job_saves_the_advert_and_its_documents(tmp_path, channel) -> None:
    """With the plain test browser, and the full one, which shows PDFs instead of saving them."""
    from playwright.sync_api import Error, sync_playwright

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body, kind, status = TRAC_ADVERT.encode(), "text/html; charset=utf-8", 200
            if "vdoc=1" in self.path:
                body, kind = b"%PDF-1.4 job description", "application/pdf"
            elif "vdoc" in self.path:
                status = 404
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    layout = paths.DataLayout(tmp_path / "data").ensure()
    url = f"http://127.0.0.1:{server.server_port}/job-advert/123"
    try:
        with sync_playwright() as p, db.open_db(layout.db_path) as conn:
            try:
                browser = p.chromium.launch(channel=channel) if channel else p.chromium.launch()
            except Error as exc:
                pytest.skip(f"browser not available: {exc}")
            nav = Navigator(browser.new_page(), pause=no_pause, cookie_wait_ms=0)
            _, folder, failed = job_page.fetch_job(nav, layout, conn, url)
            again = job_page.fetch_job(nav, layout, conn, url)[1]
            browser.close()
            job = conn.execute("SELECT * FROM jobs").fetchall()
    finally:
        server.shutdown()
    assert again == folder
    assert [p.read_bytes() for p in (folder / "attachments").iterdir()] == [
        b"%PDF-1.4 job description"
    ]
    assert failed == ["Missing (PDF)"]
    assert "### Qualifications (essential)" in (folder / "advert.md").read_text(encoding="utf-8")
    assert len(job) == 1 and job[0]["trac_ref"] == "123"
    assert "MRCEM" in job[0]["person_spec_text"]
    assert len(json.loads(job[0]["attachments_json"])) == 1


# --------------------------------------------------------------------------- forms


def _select(name: str, label: str, options: dict[str, str], extra: str = "") -> str:
    items = "".join(f'<option value="{v}">{t}</option>' for v, t in options.items())
    return f"""<div class="form-widget-container" id="{name}_container" {extra}>
<label class="form-label" for="{name}">{label}<span class="required-suffix"> *</span></label>
<select id="{name}" name="{name}"><option value="" selected>Please select...</option>{items}
</select></div>"""


YES_NO = {"1": "Yes", "0": "No"}
P = "PreAppQuestions"
START = f"""<main><form id="{P}">
{_select(f"{P}.Internal", "Are you currently an employee of Example NHS Trust?", YES_NO)}
<div class="form-widget-container" id="{P}.Immigration_container">
 <span class="form-label">Choose your immigration status<span class="required-suffix">
 <span aria-hidden="true"> *</span><span> (required)</span></span></span>
 <input type="radio" id="i1" name="imm" value="50"><label for="i1">I am a British citizen</label>
 <input type="radio" id="i2" name="imm" value="29"><label for="i2">I do not have a visa</label>
</div>
<div class="form-widget-container" id="{P}.Details_container">
 <label class="form-label" for="d">Anything to add about your immigration status</label>
 <textarea id="d" name="d"></textarea></div>
{_select(f"{P}.Q1", "Do you hold a GMC Registration?", YES_NO)}
{_select(f"{P}.Q2", "Do you have 12 months NHS experience?", YES_NO)}
{_select(f"{P}.Q3", "Hidden follow-up", YES_NO, 'style="display: none;"')}
<div class="form-widget-container" id="{P}.AcceptPrivacyPolicy_container">
 <input type="checkbox" required id="p" name="p" value="1"><label for="p">I agree</label>
 <input type="hidden" name="p2"></div></form></main>"""


def _profile() -> m.ApplicantProfile:
    return m.ApplicantProfile(
        right_to_work=m.RightToWork(status="I do not have a visa"),
        registrations=[m.Registration(body="General Medical Council", number="7654321")],
        employment=[m.Employment(employer="City Hospital", role="Doctor", start="2025-01")],
    )


def test_start_questions_use_facts_only() -> None:
    form = start_questions.read_start_form(START)
    found = start_questions.answer(form, _profile(), {}, privacy_accepted=False)
    assert found.values == {f"{P}.Internal": "0", f"{P}.Immigration": "29", f"{P}.Q1": "1"}
    assert [q.label for q in found.questions] == [
        "Do you have 12 months NHS experience?",
        "I agree",
    ]
    empty = start_questions.answer(form, m.ApplicantProfile(), {}, privacy_accepted=False)
    assert empty.values == {}


def test_start_questions_reuse_the_applicants_answers(tmp_path) -> None:
    store = tmp_path / "answers.json"
    answers.save(store, "Do you have 12 months NHS experience?", "Yes")
    answers.save(store, "Do you have 12 months NHS experience? *", "No")  # replaces the first
    form = start_questions.read_start_form(START)
    found = start_questions.answer(form, _profile(), answers.load(store), privacy_accepted=True)
    assert found.complete
    assert found.values[f"{P}.Q2"] == "0"
    assert found.values[f"{P}.AcceptPrivacyPolicy"] == "1"


def test_a_similar_employer_name_is_asked_about() -> None:
    profile = _profile()
    profile.employment[0].employer = "Example Hospital"
    form = start_questions.read_start_form(START)
    found = start_questions.answer(form, profile, {}, privacy_accepted=True)
    assert f"{P}.Internal" in [q.id for q in found.questions]


def test_never_starts_from_an_unsubmitted_application() -> None:
    page = """<form id="SelectStartingSource"><div class="form-widget-container"
    id="SelectStartingSource.PreviousAppID_container"><label class="col-form-label">Recent</label>
    <select id="s" name="s"><option value="30">Never submitted</option>
    <option value="20">Submitted</option><option value="10">Older</option></select></div></form>"""
    assert start_questions.choose_source(page, {"10", "20"}) == ("AppForm", "20")
    assert start_questions.choose_source(page, set()) == ("OnlineCV", None)


def test_read_form_limits_sections_and_values() -> None:
    page = """<main><h3>Supporting information</h3>
    <div class="form-widget-container" id="a_container"><label class="form-label" for="a">Statement
    (maximum 1,500 words)</label><textarea id="a" name="a" maxlength="9000"> Hello </textarea></div>
    <div class="form-widget-container" id="b_container"><label class="form-label" for="b">Town
    </label><input id="b" name="b" maxlength="50" value="Leeds"></div>
    <h3>Referees</h3><div class="form-widget-container" id="group">
    <div class="form-widget-container" id="c_container"><label class="form-label">Start</label>
    <input type="date" name="c"></div></div></main>"""
    schema = read_form(page)
    assert [s.title for s in schema.sections] == ["Supporting information", "Referees"]
    a, b, c = schema.fields
    assert (a.type, a.limit.kind, a.limit.value, a.value) == ("textarea", "words", 1500, "Hello")
    assert (b.limit.kind, b.limit.value, b.prefilled) == ("characters", 50, True)
    assert (c.type, c.locator, c.required) == ("date", 'input[name="c"]', False)


def test_read_job_command(tmp_path, monkeypatch) -> None:
    """The whole command, through the real sign-in code, against a simulated Trac."""
    from contextlib import contextmanager

    from typer.testing import CliRunner

    from tests.browser import fixture_html, offline_page
    from tracpilot.cli import app
    from tracpilot.config import Limits, Settings, save_settings
    from tracpilot.trac import session

    layout = paths.DataLayout(tmp_path / "data").ensure()
    paths.write_data_dir(layout.root)
    quick = Limits(min_delay_seconds=0.5, max_delay_seconds=0.5)
    save_settings(Settings(limits=quick), layout.settings_file)
    m.save_profile(layout.profile_json, _profile())
    advert = TRAC_ADVERT.replace("</main>", START.removeprefix("<main>"))

    def trac(request):
        if "/job-advert/123" in request.url:
            return 200, advert
        if "/documents" in request.url:
            return None
        return 200, fixture_html("trac/dashboard.html")

    @contextmanager
    def open_context(headed=False):
        with offline_page(trac) as page:
            yield page.context

    monkeypatch.setattr(session, "open_context", open_context)
    result = CliRunner().invoke(app, ["dev-read-job", "123"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "3 essential and 1 desirable" in result.output
    assert "0 of 2 documents" in result.output
    assert "3 answered from the profile" in result.output
    assert "To ask: Do you have 12 months NHS experience?" in result.output
    assert list(layout.applications.glob("*_123/job.json"))

    advert = "<main><h2>Vacancy closed</h2></main>"
    result = CliRunner().invoke(app, ["dev-read-job", "123"])
    assert result.exit_code == 1 and "Couldn't read the job" in result.output


# --------------------------------------------------------------------------- the whole form


def _row(name: str, title: str) -> str:
    button = f'<input type="button" value="Open" id="blk_1_App.Edit_Fieldset_{name}"'
    return f"""<div class="list-group-item"><div class="field-caption">{title}</div>
<div class="open-form-widget">{button} onclick="openSection('{name}')"></div></div>"""


# Like Trac: "Open" shows a loading message, then the questions, all without a new address.
FORM_PAGE = f"""<main id="main-content"><h2>Application for employment</h2>
{_row("persdetails", "Personal details")}{_row("info", "Supporting information")}
{_row("broken", "Never opens")}
<input type="button" value="Mark section as complete" onclick="location='/bad'">
<input type="button" value="Submit application" onclick="location='/bad'"></main>
<script>
const parts = {{
 persdetails: '<div class="form-widget-container" id="t_container"><label class="form-label" '
  + 'for="t">Town</label><input id="t" name="t" value="Leeds"></div>',
 info: '<div class="form-widget-container" id="s_container"><label class="form-label" for="s">'
  + 'Statement (maximum 1500 words)</label><textarea id="s" name="s"></textarea></div>'}};
function openSection(name) {{
  if (!parts[name]) return;
  window.jQuery = {{active: 1}};
  const main = document.querySelector('main');
  main.insertAdjacentHTML('beforeend', '<p>Loading</p>');
  setTimeout(() => {{ window.jQuery.active = 0; main.lastChild.outerHTML = parts[name]; }}, 400);
}}
</script>"""


def test_walk_application_opens_each_section_and_nothing_else() -> None:
    from tests.browser import offline_page
    from tracpilot.trac.form_reader import FormNotShown, walk_application

    asked: list[str] = []
    seen: list[tuple] = []

    def trac(request):
        asked.append(f"{request.method} {request.url}")
        return 200, FORM_PAGE if "/application/77?" in request.url else "<main>Sent</main>"

    with offline_page(trac) as page:
        nav = Navigator(page, pause=no_pause, cookie_wait_ms=0)
        schema, failed = walk_application(
            nav, "77", lambda *a: seen.append(a), wait_seconds=2, steady_seconds=0.3
        )
        with pytest.raises(FormNotShown):
            walk_application(nav, "88")
    assert [(s.title, [f.id for f in s.fields]) for s in schema.sections] == [
        ("Personal details", ["t"]),
        ("Supporting information", ["s"]),
    ]
    assert schema.fields[1].limit.value == 1500
    assert failed == ["Never opens"]
    assert seen == [("persdetails", "Personal details", 1), ("info", "Supporting information", 1)]
    assert all(a.startswith("GET") and "/bad" not in a for a in asked)


def test_capture_notices_sections_opened_in_the_page(tmp_path) -> None:
    from tests.browser import offline_page
    from tracpilot.trac.capture import CaptureSession

    with offline_page(lambda _r: (200, FORM_PAGE)) as page:
        page.goto("https://apps.trac.jobs/application/77?x=1")
        cap = CaptureSession(tmp_path)
        cap.capture(page)
        for _ in range(3):
            cap.notice_changes(page)
        assert cap.count == 1  # nothing changed
        page.locator("[id$='Edit_Fieldset_info']").click()
        for _ in range(8):
            cap.notice_changes(page)
            page.wait_for_timeout(150)
    assert cap.count == 2
    assert 'id="s_container"' in sorted(tmp_path.glob("*.html"))[1].read_text(encoding="utf-8")


def test_dates_groups_and_copied_declarations() -> None:
    def part(name: str, options: str) -> str:
        return f"""<label class="col-form-label visually-hidden" for="d.{name}">{name}</label>
        <select id="d.{name}"><option value="Null"> </option>{options}</select>"""

    page = f"""<main><div class="form-widget-container core-widget-datetime" id="d_container">
    <span class="col-form-label">Start date</span><input type="hidden" id="d" value="POST">
    {part("month", '<option value="9" selected>September</option>')}
    {part("year", '<option value="2022" selected>2022</option>')}</div>
    <div class="form-widget-container" id="e_container"><span class="form-label">Type</span>
    <input type="checkbox" name="e" value="1" checked><input type="checkbox" name="e" value="2">
    <input type="checkbox" name="e" value="3" checked></div>
    <div class="form-widget-container" id="a_container"><label class="col-form-label" for="a">I
    agree to the above declaration</label><input type="checkbox" id="a" name="a" value="1" checked>
    </div></main>"""
    date, group, agree = read_form(page).fields
    assert (date.type, date.label, date.value) == ("date", "Start date", "2022-09")
    assert [(p.name, p.locator, p.values) for p in date.parts] == [
        ("month", '[id="d.month"]', ["9"]),
        ("year", '[id="d.year"]', ["2022"]),
    ]
    assert group.value == "1,3" and group.prefilled
    assert agree.is_declaration and not agree.prefilled  # Trac's copied tick doesn't count
