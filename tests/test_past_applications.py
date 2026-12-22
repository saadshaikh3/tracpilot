from __future__ import annotations

import json
import re

import pytest

from tests.browser import fixture_html, no_pause, offline_page
from tests.test_cv_import import _tiny_pdf
from tracpilot import db, paths
from tracpilot.reconcile.status_sync import TracApplication
from tracpilot.storage import archive
from tracpilot.trac import past_applications as pa
from tracpilot.trac.session import Navigator

BASE = "https://apps.trac.jobs"


def test_header_parsed_from_real_markup() -> None:
    header = pa.parse_application_header(fixture_html("trac/application_summary_submitted.html"))
    assert header == pa.ApplicationHeader(
        application_id="100000001",
        job_ref="100-EX-1000001",
        title="Clinical Fellow in Emergency Medicine",
        status_text="Interview",
        status_date="Last update: 14-Dec-2026",
    )
    assert pa.parse_application_header("<html><body>nothing</body></html>") is None


def test_page_to_text_writes_out_answers() -> None:
    text = pa.page_to_text(fixture_html("trac/application_view_submitted.html"))
    assert "## Personal information" in text
    assert "First name: Alex" in text
    assert "7654321" in text
    assert "[x] I am a British citizen" in text
    assert "Graduate visa" not in text  # unticked option dropped
    assert "No" in text and "Please select" not in text
    assert "Town Hospital NHS Trust | Senior House Officer | 01/2022" in text
    assert "I have worked in emergency medicine since 2022." in text
    for hidden in ("secret-should-not-appear", "token-should-not-appear", "var x", "Print"):
        assert hidden not in text


def test_document_links_only_trac_files() -> None:
    html = fixture_html("trac/application_summary_submitted.html")
    links = pa.document_links(html, f"{BASE}/application/100000001")
    assert [link.url for link in links] == [f"{BASE}/application/100000001/document/download/555"]
    assert links[0].text == "ALS certificate.pdf"


def test_drafts_are_not_imported() -> None:
    row = TracApplication("1", "R", "T", "E", "Draft", None, None, {}, None)
    assert not pa.is_submitted(row)
    assert pa.is_submitted(
        TracApplication("1", "R", "T", "E", "Unsuccessful", None, None, {}, None)
    )


def test_filename_from_headers() -> None:
    assert pa._filename_from('attachment; filename="ALS cert.pdf"', "u", 1) == "ALS cert.pdf"
    assert pa._filename_from(None, f"{BASE}/x/download/555", 2) == "555"
    assert pa._filename_from(None, f"{BASE}/", 3) == "document-3"


@pytest.mark.parametrize(
    ("text", "slug"),
    [("Wye Valley NHS Trust", "wye-valley-nhs-trust"), ("Café & Co.", "cafe-co"), ("", "unknown")],
)
def test_slugify(text: str, slug: str) -> None:
    assert archive.slugify(text) == slug


def test_folder_and_file_names() -> None:
    name = archive.application_folder_name("2026-12-14T00:00", "Trust A", "Doctor", "100-EX-1")
    assert name == "2026-12-14_trust-a_doctor_100-ex-1"
    assert archive.safe_filename("..\\evil/../a:b?.pdf") == "a_b_.pdf"
    assert archive.safe_filename("   ") == "document"


# A draft whose vacancy closed: no download link and no submission date (seen 2026-12-22).
NEVER_SUBMITTED = re.sub(
    r"<h2>Application history</h2>.*?</main>",
    "<h2>Application history</h2><p>Draft: Started application date: 13-Dec-2026</p></main>",
    fixture_html("trac/application_summary_submitted.html"),
    flags=re.DOTALL,
)
PDF_HEADERS = {"content-type": "application/pdf"}


class FakeTrac:
    """Serves the applications list (one page of three) and the application pages."""

    def __init__(self) -> None:
        self.visited: list[str] = []

    def __call__(self, request):
        url = request.url
        self.visited.append(url)
        if "/applicationlist" in url:
            if "_pg=2" in url:
                return 200, "<html><body><main>No more</main></body></html>"
            return 200, fixture_html("trac/application_list.html")
        if "DownloadApp" in url:
            raise AssertionError("the download link must be fetched, not opened as a page")
        if "/application/100000002" in url:
            return 200, NEVER_SUBMITTED
        if re.search(r"/application/\d+", url):
            return 200, fixture_html("trac/application_summary_submitted.html")
        return None


def test_import_saves_copy_documents_and_index(tmp_path, monkeypatch) -> None:
    layout = paths.DataLayout(tmp_path / "data").ensure()
    form = _tiny_pdf(["GMC number 7654321 and six months in emergency medicine"])

    def fake_fetch(page, url):
        if "DownloadApp" in url:
            return 200, PDF_HEADERS, form
        name = 'attachment; filename="ALS certificate.pdf"'
        return 200, PDF_HEADERS | {"content-disposition": name}, b"%PDF"

    monkeypatch.setattr(pa, "_fetch", fake_fetch)
    trac = FakeTrac()
    said: list[str] = []
    with offline_page(trac) as page, db.open_db(layout.db_path) as conn:
        nav = Navigator(page, pause=no_pause, cookie_wait_ms=0)
        # An import from before the form was downloaded is done again.
        old = pa.ImportedApplication("100000001", "R", "T", "E", "X", None, "applications/old")
        db.record_import(conn, old)

        imported = pa.import_submitted_applications(nav, layout, conn, progress=said.append)
        assert [i.application_id for i in imported] == ["100000001", "100000003"]
        assert any("never submitted" in line for line in said)
        first = imported[0]
        assert first.documents == ["ALS certificate.pdf"]
        folder = layout.root / first.folder
        assert folder.name.startswith("2026-10-17_")  # submitted, not when the status changed
        copy = folder / pa.COPY_DIR
        names = {"summary.html", "application.pdf", "application.md", "meta.json"}
        assert {p.name for p in copy.iterdir()} == names
        text = (copy / "application.md").read_text("utf-8")
        assert "GMC number 7654321" in text and "Employer blurb" not in text
        meta = json.loads((copy / "meta.json").read_text("utf-8"))
        assert meta["submission_date"] == "2026-10-17" and meta["text_chars"] > 20
        assert [r["application_id"] for r in db.recent_imports(conn)] == ["100000003", "100000001"]

        # A second run finds nothing new and opens no application pages.
        trac.visited.clear()
        assert pa.import_submitted_applications(nav, layout, conn) == []
        assert not any(re.search(r"/application/\d+", u) for u in trac.visited)

        # --all downloads again into the same folders.
        again = pa.import_submitted_applications(nav, layout, conn, reimport=True, limit=1)
        assert again[0].folder == first.folder


def test_one_failed_download_does_not_stop_the_rest(tmp_path, monkeypatch) -> None:
    layout = paths.DataLayout(tmp_path / "data").ensure()
    answers = iter([(500, {}, b"")])
    html = b"<main><h2>Employment</h2><p>Town Hospital</p></main>"
    ok = (200, {"content-type": "text/html"}, html)
    monkeypatch.setattr(pa, "_fetch", lambda page, url: next(answers, ok))
    said: list[str] = []
    with offline_page(FakeTrac()) as page, db.open_db(layout.db_path) as conn:
        nav = Navigator(page, pause=no_pause, cookie_wait_ms=0)
        imported = pa.import_submitted_applications(nav, layout, conn, progress=said.append)
        assert [i.application_id for i in imported] == ["100000003"]
        assert any("try next time" in line for line in said)
        assert len(list(layout.applications.iterdir())) == 1  # nothing left by the failed one
        md = layout.root / imported[0].folder / pa.COPY_DIR / "application.md"
        assert "Town Hospital" in md.read_text("utf-8")
        # The failed one is picked up by the next run.
        again = pa.import_submitted_applications(nav, layout, conn)
        assert [i.application_id for i in again] == ["100000001"]


def test_submission_date() -> None:
    page = fixture_html("trac/application_summary_submitted.html")
    assert pa.submission_date(page) == "2026-10-17"
    assert pa.submission_date(NEVER_SUBMITTED) is None


def test_fetch_downloads_through_the_browser() -> None:
    """A real local server and a real download, with checks like Trac's."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    from playwright.sync_api import sync_playwright

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            browser = (
                "text/html" in self.headers.get("Accept", "")
                and self.headers.get("Sec-Fetch-Mode") == "navigate"
            )
            signed_in = "prs=abc" in self.headers.get("Cookie", "")
            if "DownloadApp" in self.path and not (browser and signed_in):
                self.send_response(403)
                self.end_headers()
                return
            is_file = "DownloadApp" in self.path
            body = b"%PDF-1.4 form" if is_file else b"<main><h1>Summary</h1></main>"
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf" if is_file else "text/html")
            if is_file:
                self.send_header("Content-Disposition", 'attachment; filename="My form.pdf"')
            else:
                self.send_header("Set-Cookie", "prs=abc; path=/")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            nav = Navigator(page, pause=no_pause, cookie_wait_ms=0)
            nav.goto(f"{base}/application/1")
            # Outside the browser window the server refuses, as Trac does.
            assert page.context.request.get(f"{base}/application/1?DownloadApp=1").status == 403
            for _ in range(2):  # twice in a row: listeners and page state are left clean
                status, headers, body = pa._fetch(nav, f"{base}/application/1?DownloadApp=1")
                assert (status, body) == (200, b"%PDF-1.4 form")
                assert "My form.pdf" in headers["content-disposition"]
            assert page.url == f"{base}/application/1"  # still on the summary page
            status, headers, body = pa._fetch(nav, f"{base}/page")
            assert status == 200 and b"Summary" in body and "html" in headers["content-type"]
            browser.close()
    finally:
        server.shutdown()


def test_submission_in_september(tmp_path) -> None:
    html = "<main><dl><dt>Submission date</dt><dd>21-Sept-2026</dd></dl></main>"
    assert pa.submission_date(html) == "2026-09-21"
    # A copy saved before "Sept" was understood gets its date from the saved page.
    layout = paths.DataLayout(tmp_path / "data").ensure()
    copy = layout.applications / "x" / "trac_copy"
    copy.mkdir(parents=True)
    (copy / "meta.json").write_text('{"submission_date": null}', encoding="utf-8")
    (copy / "summary.html").write_text(html, encoding="utf-8")
    assert pa.read_meta(layout, "applications/x")["submission_date"] == "2026-09-21"
