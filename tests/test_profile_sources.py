from __future__ import annotations

import json
import os

from tracpilot import db, paths
from tracpilot.config import ProfileSources, Settings
from tracpilot.profile import sources
from tracpilot.trac.past_applications import ImportedApplication

LONG = "Clinical experience in emergency medicine. " * 10


def make_import(
    layout, conn, app_id: str, date: str, text: str, docs: dict[str, str] | None = None
):
    folder = layout.applications / f"{date}_trust_job_{app_id}"
    (folder / "trac_copy").mkdir(parents=True)
    (folder / "trac_copy" / "application.md").write_text(text, encoding="utf-8")
    meta = {"submission_date": date, "text_chars": len(text)}
    (folder / "trac_copy" / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    for name, body in (docs or {}).items():
        (folder / "attachments").mkdir(exist_ok=True)
        (folder / "attachments" / name).write_text(body, encoding="utf-8")
    db.record_import(
        conn,
        ImportedApplication(
            application_id=app_id,
            job_ref=f"REF-{app_id}",
            title=f"Job {app_id}",
            employer="Trust",
            status_text="Interview",
            status_date=date,
            folder=folder.relative_to(layout.root).as_posix(),
            documents=list(docs or {}),
            text_chars=len(text),
        ),
    )


def test_application_sources_newest_first_with_documents(tmp_path) -> None:
    layout = paths.DataLayout(tmp_path / "data").ensure()
    with db.open_db(layout.db_path) as conn:
        make_import(layout, conn, "100", "2026-01-05", "old form")
        make_import(
            layout,
            conn,
            "300",
            "2026-12-05",
            "newest form",
            {"ATLS.txt": "ATLS certificate 2026", "photo.png": "not text"},
        )
        make_import(layout, conn, "200", "2026-06-05", "middle form")
        found = sources.application_sources(layout, conn, 2)
    assert [s.ref for s in found] == ["300", "200"]
    assert "Attached document: ATLS.txt" in found[0].text and "photo.png" not in found[0].text
    assert found[0].date == "2026-12-05" and found[0].kind == "trac_application"


def test_document_sources_use_newest_cv_and_context(tmp_path) -> None:
    layout = paths.DataLayout(tmp_path / "data").ensure()
    (layout.cv / "2025-01-01_cv.txt").write_text("old CV " + LONG, encoding="utf-8")
    newest = layout.cv / "2026-12-01_cv.txt"
    newest.write_text("new CV " + LONG, encoding="utf-8")
    (layout.context / "notes.md").write_text("Audit on sepsis", encoding="utf-8")
    found = sources.document_sources(layout)
    assert [s.kind for s in found] == ["cv", "document"]
    assert found[0].text.startswith("new CV") and found[0].date == "2026-12-01"


def test_gather_respects_settings_and_order(tmp_path) -> None:
    layout = paths.DataLayout(tmp_path / "data").ensure()
    (layout.cv / "2026-06-01_cv.txt").write_text("CV " + LONG, encoding="utf-8")
    with db.open_db(layout.db_path) as conn:
        make_import(layout, conn, "300", "2026-12-05", "newest form")
        make_import(layout, conn, "100", "2026-01-05", "old form")
        both = sources.gather(layout, conn, Settings())
        assert [s.ref for s in both] == ["300", "cv/2026-06-01_cv.txt", "100"]
        only_docs = Settings(profile_sources=ProfileSources(past_applications=False))
        assert [s.kind for s in sources.gather(layout, conn, only_docs)] == ["cv"]
        only_apps = Settings(profile_sources=ProfileSources(documents=False, recent_applications=1))
        assert [s.ref for s in sources.gather(layout, conn, only_apps)] == ["300"]


def test_at_least_one_source_required() -> None:
    import pytest
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        ProfileSources(past_applications=False, documents=False)


def test_add_documents_from_file_and_folder(tmp_path) -> None:
    layout = paths.DataLayout(tmp_path / "data").ensure()
    one = tmp_path / "Alex.pdf"
    one.write_bytes(b"pdf")
    [copied] = sources.add_documents(layout, one)
    assert copied.parent == layout.cv

    folder = tmp_path / "docs"
    (folder / "sub").mkdir(parents=True)
    (folder / "My_CV.docx").write_bytes(b"docx")
    (folder / "sub" / "ALS certificate.pdf").write_bytes(b"pdf")
    (folder / "photo.jpg").write_bytes(b"jpg")
    copied = sources.add_documents(layout, folder)
    assert {p.parent.name for p in copied} == {"cv", "context"}
    assert (layout.context / "ALS certificate.pdf").exists()
    assert not (layout.context / "photo.jpg").exists()
    # Copying again doesn't duplicate.
    sources.add_documents(layout, folder)
    assert len(os.listdir(layout.context)) == 1


def test_summary_written(tmp_path) -> None:
    import json

    layout = paths.DataLayout(tmp_path / "data").ensure()
    path = sources.write_summary(layout, [sources.Source("cv", "CV: a", None, "cv/a", "text")])
    assert json.loads(path.read_text("utf-8")) == [
        {"kind": "cv", "label": "CV: a", "date": None, "ref": "cv/a", "chars": 4}
    ]
