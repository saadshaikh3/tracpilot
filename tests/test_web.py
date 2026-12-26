from __future__ import annotations

import re
import time
from datetime import date

import pytest
from fastapi.testclient import TestClient

from tests.test_drafting import Model, critique, draft, layout, output  # noqa: F401
from tracpilot import db
from tracpilot.config import FilterSet
from tracpilot.db import AppStatus, StatusSource
from tracpilot.drafting import drafter
from tracpilot.drafting.backends import base
from tracpilot.profile import answers
from tracpilot.reconcile import sync
from tracpilot.reconcile.status_sync import TracApplication
from tracpilot.trac.search import JobSummary, rejection_reason
from tracpilot.web import analytics, server

GATE_PORT = 5555
QUESTIONS = {
    "Do you have any criminal convictions?": "No",
    "Are you subject to a fitness to practise investigation?": "No",
    "Did you use AI to write this application?": "Yes",
}


class Browser:
    """A signed-in browser: sends the Origin header with forms, as browsers do."""

    def __init__(self, layout, trac=None) -> None:
        self.gate = server.Gate(GATE_PORT)
        self.app = server.create_app(layout, self.gate, trac)
        self.client = TestClient(self.app, base_url=self.gate.origin)
        self.client.get(self.gate.link)

    def get(self, path: str):
        return self.client.get(path)

    def post(self, path: str, data: dict | None = None):
        return self.client.post(path, data=data, headers={"origin": self.gate.origin})


@pytest.fixture
def browser(layout) -> Browser:
    draft(layout, Model(output("I treated acutely unwell adults.")))
    return Browser(layout)


def status(layout) -> str:
    with db.open_db(layout.db_path) as conn:
        return conn.execute("SELECT status FROM applications").fetchone()[0]


def saved(layout):
    return drafter.load_draft(drafter.job_folder(layout, "555"))


def answer_all(browser: Browser) -> object:
    page = browser.get("/review/555").text
    data: dict = {"n": []}
    for number, question in re.findall(r'name="question:(\d+)" value="([^"]+)"', page):
        if question in QUESTIONS:
            data["n"].append(number)
            data[f"question:{number}"] = question
            data[f"answer:{number}"] = QUESTIONS[question]
    return browser.post("/review/555/answers", data)


def approve(browser: Browser):
    page = browser.get("/review/555").text
    version = re.search(r'name="version" value="(\w+)"', page)
    return browser.post(
        "/review/555/approve", {"agree": "yes", "version": version[1] if version else ""}
    )


def test_only_the_browser_with_the_link_gets_in(browser) -> None:
    gate = browser.gate
    stranger = TestClient(browser.app, base_url=gate.origin)
    assert stranger.get("/").status_code == 403
    assert stranger.get("/static/app.css").status_code == 403
    assert stranger.get("/open?token=wrong").status_code == 403
    assert stranger.get(gate.link).status_code == 403  # already used
    assert browser.get("/").status_code == 200
    # Another website: a name pointing here, or a form posted from elsewhere.
    assert browser.client.get("/", headers={"host": "evil.example:5555"}).status_code == 403
    for headers in ({}, {"origin": "https://evil.example"}):
        assert browser.client.post("/review/555/skip", headers=headers).status_code == 403
    assert "default-src 'self'" in browser.get("/").headers["content-security-policy"]


def test_answer_edit_and_approve(browser, layout) -> None:
    assert "4 questions for you" in browser.get("/review").text
    page = browser.get("/review/555").text
    assert "Only you can answer this one" in page and "Before you can approve" in page
    assert "can&#39;t be approved" in approve(browser).text

    answer_all(browser)
    given = answers.load(layout.answers_json)
    assert len(given) == 2  # the question about how it was written is never reused
    values = {v.field_id: (v.shown, v.origin) for v in saved(layout).values}
    assert values["ai"] == ("Yes", "applicant")
    assert values["ftp2"] == ("Not applicable", "not_applicable")
    assert status(layout) == "drafted"

    text = "I treated acutely unwell adults for 7 years."
    browser.post("/review/555/save", {"statement": text, "value:spec": "Acute medicine"})
    result = saved(layout)
    assert result.edited_by_applicant and result.supporting_statement == text
    assert [(p.kind, p.hard) for p in result.problems] == [("number", False)]

    assert "Tick the box" in browser.post("/review/555/approve", {}).text
    stale = browser.post("/review/555/approve", {"agree": "yes", "version": "old"})
    assert "has changed" in stale.text and status(layout) == "drafted"
    assert "Approved" in approve(browser).text
    assert status(layout) == "approved" and saved(layout).approved_at

    # Any change needs a new approval.
    browser.post("/review/555/save", {"statement": "I treated unwell adults."})
    assert status(layout) == "drafted" and saved(layout).approved_at is None


def test_approval_needs_the_real_form_and_clean_text(browser, layout) -> None:
    answer_all(browser)
    browser.post("/review/555/save", {"statement": "word " * 61})
    assert "the limit is 60" in approve(browser).text
    browser.post("/review/555/save", {"statement": "I treated unwell adults."})
    (drafter.load_job(layout, "555").folder / "form_schema.json").unlink()
    assert "been read from Trac yet" in approve(browser).text
    assert status(layout) != "approved"


def test_an_unsupported_claim_needs_the_applicant(browser, layout) -> None:
    bad = output("I led resuscitations.", quote="led resuscitations")
    draft(layout, Model(bad, bad))
    answer_all(browser)
    assert "Not found in your profile" in browser.get("/review/555").text
    assert "can&#39;t be approved" in approve(browser).text
    browser.post("/review/555/confirm-claim", {"claim": "Treated adults"})
    approve(browser)
    assert status(layout) == "approved"


def test_dismissing_and_answering_extra_questions(browser, layout) -> None:
    extra = [{"field_id": None, "question": q} for q in ("Any ultrasound training?", "ATLS?")]
    # Only a first version asks these, and the browser fixture has already made one.
    next(layout.applications.glob("*_555/draft.json")).unlink()
    draft(layout, Model(output("I treated adults.", missing_info=extra)))
    required = "Do you have any criminal convictions?"
    assert "requires an answer" in browser.post("/review/555/dismiss", {"question": required}).text
    browser.post("/review/555/dismiss", {"question": "ATLS?"})
    data = {"n": "1", "question:1": "Any ultrasound training?", "answer:1": "FAST course, 2024"}
    browser.post("/review/555/answers", data)
    assert not [m for m in saved(layout).missing_info if m.field_id is None]
    # The answer is a fact for the next version, and neither question comes back.
    model = Model(output("I completed a FAST course in 2024."))
    draft(layout, model)
    assert "FAST course, 2024" in model.asked[0] and "- ATLS?" in model.asked[0]


def test_skip_reject_and_restore(browser, layout) -> None:
    for action, expected in (("skip", "skipped"), ("reject", "draft_rejected")):
        browser.post(f"/review/555/{action}")
        assert status(layout) == expected
        assert "Set aside" in browser.get("/review").text
        browser.post("/review/555/restore")
        assert status(layout) == "needs_input"


def wait_for_rewrite(browser: Browser) -> None:
    deadline = time.monotonic() + 20
    while browser.app.state.rewrites.running and time.monotonic() < deadline:
        time.sleep(0.02)
    assert browser.app.state.rewrites.running is None


def test_new_version_keeps_the_applicants_answers(browser, layout, monkeypatch) -> None:
    answer_all(browser)
    model = Model(output("I treated acutely unwell adults well."), critique(4))
    monkeypatch.setattr(base, "make_backend", lambda *_a, **_k: model)
    browser.post("/review/555/rewrite", {"note": "Shorter please"})
    wait_for_rewrite(browser)
    assert "Shorter please" in model.asked[0]
    result = saved(layout)
    assert result.supporting_statement.endswith("adults well.")
    assert {v.field_id for v in result.values if v.origin == "applicant"} >= {"ai"}
    ready = browser.get("/review/555/progress").text
    assert "The new version is ready" in ready and "hx-get" not in ready  # stops asking

    def broken(*_a, **_k):
        raise base.BackendError(base.FailureKind.USAGE_LIMIT)

    monkeypatch.setattr(base, "make_backend", broken)
    browser.post("/review/555/rewrite")
    wait_for_rewrite(browser)
    assert "allowance" in browser.get("/review/555").text


def test_a_sent_application_cannot_be_changed(browser, layout) -> None:
    with db.open_db(layout.db_path) as conn:
        db.set_application_status(conn, 1, AppStatus.SUBMITTED, StatusSource.PIPELINE)
    page = browser.post("/review/555/save", {"statement": "Changed"}).text
    assert "already been sent" in page
    assert saved(layout).supporting_statement != "Changed"
    assert "Save changes" not in browser.get("/review/555").text
    browser.post("/application/1/outcome", {"status": "interview"})
    assert status(layout) == "interview"
    browser.post("/application/1/outcome", {"status": "drafted"})
    assert status(layout) == "interview"


def test_page_text_is_escaped(browser, layout) -> None:
    folder = drafter.load_job(layout, "555").folder
    (folder / "advert.md").write_text("# Job\n<script>alert(1)</script>\n- <b>x</b>", "utf-8")
    page = browser.get("/review/555").text
    assert "<script>alert" not in page and "&lt;b&gt;x" in page
    assert browser.get("/review/../../etc").status_code in (403, 404)
    assert browser.get("/review/999").status_code == 404
    assert browser.get("/application/99").status_code == 404


def test_files_stay_inside_the_data_folder(browser, layout) -> None:
    folder = drafter.load_job(layout, "555").folder
    (folder / "attachments").mkdir()
    (folder / "attachments" / "jd.pdf").write_bytes(b"%PDF-1.4")
    assert browser.get("/application/1/file/0").content == b"%PDF-1.4"
    assert browser.get("/application/1/file/5").status_code == 404
    (layout.root / "secret.pdf").write_bytes(b"x")
    with db.open_db(layout.db_path) as conn, conn:
        conn.execute("UPDATE applications SET archive_dir = '.'")
    assert browser.get("/application/1/file/0").status_code == 404


# --------------------------------------------------------------------------- status sync


def row(app_id: str, wording: str, **extra) -> TracApplication:
    values = {"job_ref": None, "title": "Clinical Fellow", "employer": "Town Trust"} | extra
    return TracApplication(application_id=app_id, status_text=wording, **values)


def test_sync_matches_adds_and_reports(layout) -> None:
    draft(layout, Model(output("I treated adults.")))
    with db.open_db(layout.db_path) as conn:
        rows = [
            row("1", "Submitted", job_ref="100-EX-555"),  # vacancy 555 is too short to match
            row("2", "Unsuccessful", details={"Grade": "(ST1/2)", "Vacancy town": "Leeds"}),
            row("3", "Draft"),
            row("4", "Longlisted"),
        ]
        conn.execute("UPDATE jobs SET trac_ref = '5555555'")
        rows[0].job_ref = "100-EX-5555555"
        result = sync.sync_rows(conn, rows, {"2": "2026-05-27"})
        apps = {a.id: a for a in analytics.applications(conn)}
        assert result.added == 2 and result.unknown == ["Longlisted"]
        assert apps[1].status is AppStatus.SUBMITTED and len(apps) == 3
        assert (apps[2].status, apps[2].band, apps[2].location, apps[2].applied) == (
            AppStatus.REJECTED,
            "ST1/2",
            "Leeds",
            "2026-05-27",
        )
        assert apps[3].status is AppStatus.EXTERNAL_APPLIED

        again = sync.sync_rows(conn, [row("1", "Interview"), *rows[1:]])
        assert again.added == 0 and len(again.good_news) == 1

        sync.map_wording(conn, "Longlisted", AppStatus.UNDER_REVIEW)
        assert db.get_application(conn, 3)["status"] == "under_review"
        assert sync.sync_rows(conn, rows).unknown == []

        db.set_application_status(conn, 2, AppStatus.OFFER, StatusSource.MANUAL)
        sync.sync_rows(conn, rows)
        assert db.get_application(conn, 2)["status"] == "offer"  # the applicant's entry wins


def test_dashboard_and_table(browser, layout) -> None:
    with db.open_db(layout.db_path) as conn:
        today = date.today().isoformat()
        sync.sync_rows(
            conn,
            [row("7", "Interview"), row("8", "Unsuccessful", title="=ED"), row("9", "Mystery")],
            {"7": today, "8": "2026-01-05"},
        )
    page = browser.get("/").text
    assert "doesn't know: <strong>Mystery" in page and "Shortlist rate by group" in page
    browser.post("/wording", {"wording": "Mystery", "status": "under_review"})
    assert "Mystery" not in browser.get("/").text
    assert "Showing 1 of 4" in browser.get("/applications?text=town+=ed").text
    assert "Showing 1 of 4" in browser.get("/applications?status=interview").text
    export = browser.get("/applications.csv").content.decode("utf-8-sig")
    assert "'=ED" in export  # not a formula
    assert not re.search(r"claude|anthropic|\bAI\b|sonnet", export, re.I)


# --------------------------------------------------------------------------- figures


def test_funnel_counts_stages_reached(layout) -> None:
    with db.open_db(layout.db_path) as conn:
        for steps in (["interview", "rejected"], ["rejected"], ["submitted"]):
            app_id = db.create_application(conn, None, AppStatus.EXTERNAL_APPLIED)
            for step in steps:
                db.set_application_status(conn, app_id, AppStatus(step), StatusSource.TRAC)
        apps = analytics.applications(conn)
    assert [(r.part, r.total) for r in analytics.funnel(apps)] == [(3, 3), (1, 3), (1, 3), (0, 3)]
    rate = analytics.breakdown(apps, lambda _a: "all")[0]
    assert (rate.part, rate.total, rate.small) == (1, 2, True)  # no answer yet: not counted


def test_closing_note() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    left = server._time_left("2026-07-01T23:59", now)
    assert round(left.total_seconds() / 3600) == 11  # British Summer Time
    assert server._closing_note("2020-01-01")[0] == "Closed 1 Jan 2020"
    assert server._closing_note(None)[0] == "Closing date not known"


def test_filters_look_at_the_grade_too() -> None:
    def job(grade: str) -> JobSummary:
        return JobSummary(vacancy_id="1", title="Trust Doctor", job_url="x", grade=grade)

    rules = FilterSet(name="x", excluded_keywords=["ST3", "dental"])
    assert rejection_reason(job("ST3+"), rules) == "excluded keyword 'ST3'"
    assert rejection_reason(job("NHS Medical & Dental: Junior Clinical Fellow"), rules) is None


def test_sync_command(layout, monkeypatch) -> None:
    from contextlib import contextmanager

    from typer.testing import CliRunner

    from tracpilot import cli, paths
    from tracpilot.trac import past_applications

    paths.write_data_dir(layout.root)

    @contextmanager
    def signed_in(*_a, **_k):
        yield None

    rows = [row("1", "Unsuccessful"), row("2", "Longlisted")]
    monkeypatch.setattr(cli, "_signed_in_trac", signed_in)
    monkeypatch.setattr(past_applications, "list_applications", lambda _nav: rows)
    result = CliRunner().invoke(cli.app, ["sync-status"])
    assert result.exit_code == 0, (result.output, result.exception)
    assert "Checked 2 applications: 2 added" in result.output and "Longlisted" in result.output
    rows.clear()
    result = CliRunner().invoke(cli.app, ["sync-status"])
    assert result.exit_code == 1 and "Nothing was changed" in result.output


def test_serve_opens_a_working_link(layout) -> None:
    """The real server on a real port."""
    import threading

    import httpx
    import uvicorn

    sock = server.free_port()
    gate = server.Gate(sock.getsockname()[1])
    running = uvicorn.Server(uvicorn.Config(server.create_app(layout, gate), log_level="error"))
    thread = threading.Thread(target=running.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    with httpx.Client(follow_redirects=True, trust_env=False) as client:
        assert client.get(gate.link, timeout=10).status_code == 200
        assert client.get(f"{gate.origin}/static/htmx.min.js").status_code == 200
    running.should_exit = True
    thread.join(10)
    assert not thread.is_alive()


def test_review_command_needs_a_data_folder_and_opens_the_browser(layout, monkeypatch) -> None:
    import webbrowser

    from typer.testing import CliRunner

    from tracpilot import cli, paths

    assert CliRunner().invoke(cli.app, ["review"]).exit_code == 1
    paths.write_data_dir(layout.root)
    opened: list[str] = []
    monkeypatch.setattr(webbrowser, "open", lambda link: opened.append(link) or True)
    monkeypatch.setattr(
        server, "serve", lambda _layout, ready, _trac: ready("http://127.0.0.1:1/open")
    )
    for command in ("review", "dashboard"):
        assert CliRunner().invoke(cli.app, [command]).exit_code == 0
    assert opened == ["http://127.0.0.1:1/open"] * 2


def test_document_text_follows_the_file(tmp_path) -> None:
    from tracpilot.profile.cv_import import read_document_text

    path = tmp_path / "notes.txt"
    path.write_text("first", "utf-8")
    assert read_document_text(path) == "first"
    path.write_text("second version", "utf-8")
    assert read_document_text(path) == "second version"
    path.unlink()
    assert read_document_text(path) is None


def test_files_can_be_read_while_they_are_replaced(tmp_path) -> None:
    import threading

    from tracpilot import paths

    path = tmp_path / "draft.json"
    paths.atomic_write_text(path, "x" * 5000)
    problems: list[Exception] = []
    stop = threading.Event()

    def read() -> None:
        while not stop.is_set():
            try:
                assert len(paths.read_text(path)) == 5000
            except Exception as exc:
                problems.append(exc)
            time.sleep(0.003)  # busier than any page, without locking the writer out

    readers = [threading.Thread(target=read) for _ in range(2)]
    for reader in readers:
        reader.start()
    try:
        for letter in "abcdefghij" * 10:
            paths.atomic_write_text(path, letter * 5000)
    finally:
        stop.set()
        for reader in readers:
            reader.join()
    assert problems == []
