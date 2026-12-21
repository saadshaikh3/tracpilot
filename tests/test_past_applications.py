from __future__ import annotations

import json
import re

import pytest

from tests.browser import fixture_html, no_pause, offline_page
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
        if re.search(r"/application/\d+/view", url):
            return 200, fixture_html("trac/application_view_submitted.html")
        if re.search(r"/application/\d+", url):
            return 200, fixture_html("trac/application_summary_submitted.html")
        return None


def test_import_saves_copy_documents_and_index(tmp_path, monkeypatch) -> None:
    layout = paths.DataLayout(tmp_path / "data").ensure()
    fetched: list[str] = []

    def fake_fetch(page, url):
        fetched.append(url)
        return (
            200,
            {
                "content-type": "application/pdf",
                "content-disposition": 'attachment; filename="ALS certificate.pdf"',
            },
            b"%PDF",
        )

    monkeypatch.setattr(pa, "_fetch", fake_fetch)
    trac = FakeTrac()
    with offline_page(trac) as page, db.open_db(layout.db_path) as conn:
        nav = Navigator(page, pause=no_pause, cookie_wait_ms=0)
        imported = pa.import_submitted_applications(nav, layout, conn)
        assert [i.application_id for i in imported] == ["100000001", "100000002", "100000003"]
        first = imported[0]
        assert first.view_page_found and first.documents == ["ALS certificate.pdf"]
        folder = layout.root / first.folder
        assert (
            folder.name == "2026-12-14_example-university-health-board_clinical-fellow-in-"
            "emergency-medicine_100-ex-1000001"
        )
        copy = folder / pa.COPY_DIR
        assert {p.name for p in copy.iterdir()} == {
            "summary.html",
            "application.html",
            "application.md",
            "meta.json",
        }
        assert "First name: Alex" in (copy / "application.md").read_text("utf-8")
        meta = json.loads((copy / "meta.json").read_text("utf-8"))
        assert meta["application_id"] == "100000001" and meta["status_text"] == "Deadline passed"
        assert (folder / pa.ATTACHMENTS_DIR / "ALS certificate.pdf").read_bytes() == b"%PDF"
        assert db.imported_application_ids(conn) == {"100000001", "100000002", "100000003"}
        assert [r["application_id"] for r in db.recent_imports(conn, 2)] == [
            "100000003",
            "100000002",
        ]

        # A second run finds nothing new and opens no application pages.
        trac.visited.clear()
        assert pa.import_submitted_applications(nav, layout, conn) == []
        assert not any(re.search(r"/application/\d+", u) for u in trac.visited)

        # --all downloads again into the same folders.
        again = pa.import_submitted_applications(nav, layout, conn, reimport=True, limit=1)
        assert again[0].folder == first.folder
